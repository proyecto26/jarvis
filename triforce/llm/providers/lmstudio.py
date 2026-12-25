"""LM Studio provider — any OpenAI-compatible Chat Completions server.

LM Studio serves every locally installed model at ``http://127.0.0.1:1234/v1``
(override with ``LMSTUDIO_BASE_URL``). The same provider works for any other
OpenAI-compatible local server (llama.cpp ``llama-server``, vLLM, ...).

Supports:
- tool calling (OpenAI ``tools`` / ``tool_calls``)
- structured output via ``params["response_schema"]`` → ``response_format``
  ``{"type": "json_schema", ...}`` (LM Studio enforces it with a grammar)
- token usage capture (``ProviderResponse.usage``)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

from triforce.llm.providers.base import Provider, ProviderResponse

logger = logging.getLogger(__name__)

DEFAULT_LMSTUDIO_BASE_URL = "http://127.0.0.1:1234/v1"


def _to_openai_tools(tools: list[dict] | None) -> list[dict] | None:
    """Accept either OpenAI-shaped tools or bare ``{name, description, parameters}``."""
    if not tools:
        return None
    out: list[dict] = []
    for t in tools:
        if t.get("type") == "function" and "function" in t:
            out.append(t)
        else:
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
            )
    return out


#: What LM Studio (llama.cpp) says when even a cut prompt does not fit.
_TOO_LONG = re.compile(r"exceeds the available context size \((\d+) tokens\)")


def refused_size(error: str) -> int | None:
    """The loaded context size, if ``error`` refuses a prompt for its length."""
    found = _TOO_LONG.search(error)
    return int(found[1]) if found else None


def _model_ids(response: Any) -> frozenset[str]:
    try:
        return frozenset(m["id"] for m in response.json()["data"])
    except (ValueError, TypeError, KeyError):
        return frozenset()


def _parse_args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"_value": parsed}
    except (TypeError, ValueError):
        return {"_raw": raw}


class LMStudioProvider(Provider):
    """OpenAI-compatible local provider (LM Studio by default)."""

    name = "lmstudio"

    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        self._base_url = (
            base_url or os.getenv("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_BASE_URL
        ).rstrip("/")
        self._api_key = api_key or os.getenv("LMSTUDIO_API_KEY", "lm-studio")
        self._last_health_check: float = 0.0
        self._last_health_result: bool = False
        self._listed: frozenset[str] = frozenset()  # model ids of the last check

    @property
    def base_url(self) -> str:
        return self._base_url

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    def health(self, timeout_ms: int = 200) -> bool:
        now = time.time()
        if now - self._last_health_check < 30:
            return self._last_health_result
        self._last_health_check = now
        try:
            import httpx

            r = httpx.get(
                f"{self._base_url}/models",
                headers=self._headers(),
                timeout=timeout_ms / 1000.0,
            )
            self._last_health_result = r.status_code == 200
            self._listed = _model_ids(r)
        except Exception as exc:  # noqa: BLE001 — health is best-effort
            logger.debug("LM Studio health check failed: %s", exc)
            self._last_health_result = False
        return self._last_health_result

    def loaded_context(self, model_id: str, timeout_s: float = 3.0) -> int | None:
        """Context size the instance ``model_id`` is loaded with (LM Studio's
        ``/api/v0/models``). None when unknown: another server, or not loaded."""
        try:
            import httpx

            r = httpx.get(
                f"{self._base_url.removesuffix('/v1')}/api/v0/models",
                headers=self._headers(),
                timeout=timeout_s,
            )
            r.raise_for_status()
            for m in r.json()["data"]:
                if m.get("id") == model_id and m.get("state") == "loaded":
                    size = m.get("loaded_context_length")
                    return size if isinstance(size, int) and size > 0 else None
        except Exception as exc:  # noqa: BLE001 — the size is optional
            logger.debug("LM Studio context lookup failed: %s", exc)
        return None

    def has_model(self, model_base_id: str) -> bool:
        """Whether the last health check listed the model: LM Studio lists the ones
        it can load. True when that check listed nothing usable."""
        return not self._listed or model_base_id in self._listed

    def build_body(
        self,
        model_base_id: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict:
        """Build the request body (separate for unit testing)."""
        params = params or {}
        body: dict[str, Any] = {
            "model": model_base_id,
            "messages": messages,
            "stream": False,
            "temperature": params.get("temperature", 0.7),
            "top_p": params.get("top_p", 0.95),
        }
        if "max_tokens" in params:
            body["max_tokens"] = params["max_tokens"]
        oa_tools = _to_openai_tools(tools)
        if oa_tools:
            body["tools"] = oa_tools
        schema = params.get("response_schema")
        if schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": params.get("response_schema_name", "response"),
                    "strict": True,
                    "schema": schema,
                },
            }
        return body

    def parse_response(self, data: dict, model_base_id: str) -> ProviderResponse:
        """Parse an OpenAI Chat Completions response (separate for unit testing)."""
        choices = data.get("choices") or [{}]
        message = choices[0].get("message", {}) or {}
        text = message.get("content") or ""
        function_calls = tuple(
            {
                "id": tc.get("id", ""),
                "name": (tc.get("function") or {}).get("name", ""),
                "args": _parse_args((tc.get("function") or {}).get("arguments")),
            }
            for tc in (message.get("tool_calls") or [])
        )
        u = data.get("usage") or {}
        usage: dict[str, int] = {}
        if u:
            details = u.get("prompt_tokens_details") or {}
            usage = {
                "input": int(u.get("prompt_tokens", 0) or 0),
                "output": int(u.get("completion_tokens", 0) or 0),
                "cached": int(details.get("cached_tokens", 0) or 0),
            }
        return ProviderResponse(
            text=text,
            function_calls=function_calls,
            raw={"finish_reason": choices[0].get("finish_reason", ""),
                 # The loaded instance that answered, which may not be the id asked for.
                 "served_model": data.get("model", "")},
            provider=self.name,
            model_id=model_base_id,
            usage=usage,
        )

    def generate(
        self,
        model_base_id: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        params: dict[str, Any] | None = None,
    ) -> ProviderResponse:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("httpx is required for the LM Studio provider") from exc

        params = params or {}
        body = self.build_body(model_base_id, messages, tools, params)
        r = httpx.post(
            f"{self._base_url}/chat/completions",
            json=body,
            headers=self._headers(),
            timeout=params.get("timeout_seconds", 120),
        )
        r.raise_for_status()
        return self.parse_response(r.json(), model_base_id)
