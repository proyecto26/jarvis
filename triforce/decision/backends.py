"""DecisionModel backends.

- ``RuleDecisionModel``     deterministic, offline; conservative floor and test double.
- ``LMStudioDecisionModel`` one json_schema-constrained call to a local LLM.
- ``JevosDecisionModel``    local ``jevos`` (MIT, github.com/feder-cr/jev) speaking
                            TypeSafe Jev's ``POST /v1/systemone`` wire format.

Every backend returns exactly one ``Answer`` per ``Question``, in order.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Sequence

from triforce.decision.types import Answer, Question

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

#: Shell fragments that are destructive or hard to reverse. Conservative on purpose.
DESTRUCTIVE_PATTERNS: tuple[str, ...] = (
    r"\brm\s+(-\w*[rf]\w*\s+)+",            # rm -rf / rm -f
    r"\bRemove-Item\b",
    r"\b(del|erase|rd|rmdir)\b",
    r"\bformat(-volume)?\b",
    r"\bmkfs\b",
    r"\bdd\s+.*\bof=",
    r"\bgit\s+(push\s+.*(--force|-f)\b|reset\s+--hard|clean\s+-\w*f)",
    r"\b(shutdown|reboot|Stop-Computer|Restart-Computer)\b",
    r"\b(Stop-Process|taskkill|kill(all)?)\b",
    r"\breg(\.exe)?\s+(delete|add)\b",
    r"\bSet-ExecutionPolicy\b",
    r"\b(curl|wget|iwr|Invoke-WebRequest)\b.*\|\s*(sh|bash|iex|Invoke-Expression)\b",
    r"\bchmod\s+-R\b|\bchown\s+-R\b",
    r"\b(drop|truncate)\s+(table|database)\b",
    r">\s*/dev/sd|>\s*\\\\\.\\",
)
_DESTRUCTIVE_RE = re.compile("|".join(DESTRUCTIVE_PATTERNS), re.IGNORECASE)


def is_destructive_command(command: str) -> bool:
    return bool(_DESTRUCTIVE_RE.search(command or ""))


class RuleDecisionModel:
    """Deterministic backend.

    - ``yesno`` questions whose key is ``destructive`` are answered with the
      destructive-pattern regex over the context.
    - Every other question gets a low-confidence answer, so the gate escalates
      instead of guessing.
    """

    name = "rules"

    def __init__(self, default_confidence: float = 0.6) -> None:
        self._default_conf = default_confidence

    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]:
        out: list[Answer] = []
        for q in questions:
            if q.kind == "yesno" and q.key == "destructive":
                hit = is_destructive_command(context)
                out.append(Answer(value=hit, confidence=0.95 if hit else 0.75))
            elif q.kind == "yesno":
                out.append(Answer(value=False, confidence=self._default_conf))
            elif q.kind == "choice":
                out.append(Answer(value=q.options[0], confidence=1.0 / len(q.options)))
            else:
                out.append(Answer(value=0.5, confidence=self._default_conf))
        return out


# ---------------------------------------------------------------------------
# LM Studio (structured output)
# ---------------------------------------------------------------------------


def _qkey(i: int) -> str:
    return f"q{i + 1}"


def _answers_schema(questions: Sequence[Question]) -> dict:
    """One required property per question (``q1``, ``q2``...).

    Avoids ``prefixItems``/``items: false``: LM Studio's grammar engine rejects
    false schemas ("false schema is not supported").
    """
    props: dict[str, Any] = {}
    for i, q in enumerate(questions):
        if q.kind == "choice":
            value: dict[str, Any] = {"type": "string", "enum": list(q.options)}
        elif q.kind == "yesno":
            value = {"type": "boolean"}
        else:
            value = {"type": "number", "minimum": 0, "maximum": 1}
        props[_qkey(i)] = {
            "type": "object",
            "properties": {
                "value": value,
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["value", "confidence"],
            "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": {
            "answers": {
                "type": "object",
                "properties": props,
                "required": list(props),
                "additionalProperties": False,
            }
        },
        "required": ["answers"],
        "additionalProperties": False,
    }


_SYSTEM = (
    "You are a decision model. You never write prose. For each numbered question, "
    "return a value and your calibrated confidence (probability you are right). "
    "If unsure, lower the confidence; do not guess high."
)


class LMStudioDecisionModel:
    name = "lmstudio"

    def __init__(
        self,
        model_base_id: str | None = None,
        provider: Any | None = None,
        timeout_seconds: float = 30,
    ) -> None:
        self._model = model_base_id or os.getenv("DECISION_MODEL", "openai/gpt-oss-20b")
        if provider is None:
            from triforce.llm.providers.lmstudio import LMStudioProvider

            provider = LMStudioProvider()
        self._provider = provider
        self._timeout = timeout_seconds

    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]:
        lines = []
        for i, q in enumerate(questions, 1):
            hint = {
                "choice": f"choose one of {list(q.options)}",
                "yesno": "true or false",
                "score": "a number from 0 (none) to 1 (maximum)",
            }[q.kind]
            lines.append(f"{_qkey(i - 1)}. {q.prompt} ({hint})")
        messages = [
            {"role": "system", "content": _SYSTEM},
            {
                "role": "user",
                "content": f"<context>\n{context}\n</context>\n\nQuestions:\n" + "\n".join(lines),
            },
        ]
        resp = self._provider.generate(
            self._model,
            messages,
            params={
                "response_schema": _answers_schema(questions),
                "response_schema_name": "decision",
                "temperature": 0,
                "max_tokens": 2048,
                "timeout_seconds": self._timeout,
            },
        )
        return parse_llm_answers(resp.text, questions)


def parse_llm_answers(text: str, questions: Sequence[Question]) -> list[Answer]:
    """Validate an LLM answer payload; anything malformed becomes confidence 0.

    Accepts ``{"answers": {"q1": {...}}}`` (current schema) or a list.
    """
    try:
        raw = json.loads(text).get("answers", {})
    except (ValueError, AttributeError):
        raw = {}
    out: list[Answer] = []
    for i, q in enumerate(questions):
        if isinstance(raw, dict):
            item = raw.get(_qkey(i))
        elif isinstance(raw, list) and i < len(raw):
            item = raw[i]
        else:
            item = None
        item = item if isinstance(item, dict) else {}
        out.append(_coerce(q, item.get("value"), item.get("confidence")))
    return out


_DEFAULTS = {"yesno": False, "score": 0.0}


def _missing(q: Question) -> Answer:
    return Answer(value=q.options[0] if q.kind == "choice" else _DEFAULTS[q.kind],
                  confidence=0.0, missing=True)


def _coerce(q: Question, value: Any, conf: Any) -> Answer:
    """Validate one raw answer; anything malformed is ``missing`` (fail closed)."""
    if isinstance(conf, (bool, str)) or (q.kind == "score" and isinstance(value, (bool, str))):
        return _missing(q)  # a mistyped probability is not a probability
    try:
        c = float(conf)
    except (TypeError, ValueError):
        return _missing(q)
    if not 0.0 <= c <= 1.0:  # also rejects NaN
        return _missing(q)
    if q.kind == "choice":
        return Answer(value=value, confidence=c) if value in q.options else _missing(q)
    if q.kind == "yesno":
        return Answer(value=value, confidence=c) if isinstance(value, bool) else _missing(q)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return _missing(q)
    return Answer(value=v, confidence=c) if 0.0 <= v <= 1.0 else _missing(q)


# ---------------------------------------------------------------------------
# jevos / TypeSafe Jev wire format
# ---------------------------------------------------------------------------

SCORE_LEVELS = ("none", "low", "medium", "high", "maximum")


def build_systemone_request(context: str, questions: Sequence[Question], model: str) -> dict:
    qs: dict[str, dict] = {}
    for i, q in enumerate(questions):
        key = q.key or f"q{i}"
        if q.kind == "yesno":
            qs[key] = {"type": "noul", "instructions": q.prompt}
        elif q.kind == "choice":
            qs[key] = {
                "type": "choice",
                "instructions": q.prompt,
                "criteria": {opt: opt for opt in q.options},
            }
        else:
            qs[key] = {"type": "score", "instructions": q.prompt, "criteria": list(SCORE_LEVELS)}
    return {"model": model, "state": context, "questions": qs}


def parse_systemone_response(data: dict, questions: Sequence[Question]) -> list[Answer]:
    """Map a ``/v1/systemone`` response to Answers.

    ``noul`` carries P(yes): value = P >= 0.5, confidence = max(P, 1-P).
    ``choice``/``score`` carry the chosen option and a ``confidence``; field names
    beyond those documented are read defensively (unknown ⇒ confidence 0).
    """
    answers = data.get("answers") or {}
    out: list[Answer] = []
    for i, q in enumerate(questions):
        a = answers.get(q.key or f"q{i}") or {}
        if q.kind == "yesno":
            raw_p = a.get("noul")
            if isinstance(raw_p, (bool, str)):
                out.append(_missing(q))
                continue
            try:
                p = float(raw_p)
            except (TypeError, ValueError):
                out.append(_missing(q))
                continue
            if not 0.0 <= p <= 1.0:
                out.append(_missing(q))
                continue
            out.append(Answer(value=p >= 0.5, confidence=max(p, 1 - p)))
        elif q.kind == "choice":
            val = a.get("choice", a.get("answer"))
            conf = a.get("confidence")
            if conf is None and isinstance(a.get("probabilities"), dict) and val is not None:
                conf = a["probabilities"].get(val)
            out.append(_coerce(q, val, conf))
        else:
            val = a.get("score", a.get("answer"))
            if isinstance(val, str) and val in SCORE_LEVELS:
                val = SCORE_LEVELS.index(val) / (len(SCORE_LEVELS) - 1)
            elif val is not None:
                # /v1/systemone returns the *expected level index* (0..levels-1),
                # always on that scale, so always normalise (0.9 -> 0.225).
                try:
                    val = float(val) / (len(SCORE_LEVELS) - 1)
                except (TypeError, ValueError):
                    val = None
            out.append(_coerce(q, val, a.get("confidence")))
    return out


class JevosDecisionModel:
    """Local jevos server. Enabled only when ``JEVOS_URL`` (or ``url``) is set."""

    name = "jevos"

    def __init__(
        self,
        url: str | None = None,
        model: str = "jev-latest",
        timeout_seconds: float = 5,
        post: Callable[..., Any] | None = None,
    ) -> None:
        self._url = (url or os.getenv("JEVOS_URL") or "").rstrip("/")
        if not self._url:
            raise RuntimeError("JevosDecisionModel needs JEVOS_URL (e.g. http://127.0.0.1:8017)")
        self._model = model
        self._timeout = timeout_seconds
        self._post = post

    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]:
        body = build_systemone_request(context, questions, self._model)
        if self._post is not None:
            data = self._post(f"{self._url}/v1/systemone", body)
        else:
            import httpx

            r = httpx.post(f"{self._url}/v1/systemone", json=body, timeout=self._timeout)
            r.raise_for_status()
            data = r.json()
        return parse_systemone_response(data, questions)


class CascadeDecisionModel:
    """Fast System-One model first; low-confidence answers go to a slower model.

    E.g. Kev-4B via llama.cpp ``/v1/systemone`` (~ms) → gpt-oss-20b in LM Studio
    (~1-2 s). Each backend failure falls through to the next one.
    """

    name = "cascade"

    def __init__(self, primary: Any, fallback: Any, min_confidence: float = 0.80) -> None:
        self._primary, self._fallback, self._min = primary, fallback, min_confidence

    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]:
        try:
            first = self._primary.ask(context, questions)
        except Exception as exc:  # noqa: BLE001
            logger.debug("primary decision backend failed: %s", exc)
            return self._fallback.ask(context, questions)
        unsure = [i for i, a in enumerate(first) if a.missing or a.confidence < self._min]
        if not unsure:
            return first
        second = self._fallback.ask(context, [questions[i] for i in unsure])
        out = list(first)
        for i, a in zip(unsure, second):
            out[i] = a
        return out


def default_decision_model() -> Any:
    """Pick the best available backend.

    ``JEVOS_URL`` set (any ``/v1/systemone`` server: jevos, llama.cpp ``llama serve``
    with Kev-4B, ``transformers serve``) + LM Studio up → cascade; else whichever
    is available; else the conservative rule backend.
    """
    choice = os.getenv("DECISION_BACKEND", "auto").lower()
    systemone = JevosDecisionModel() if os.getenv("JEVOS_URL") else None
    llm = None
    if choice in ("auto", "lmstudio", "cascade"):
        try:
            from triforce.llm.providers.lmstudio import LMStudioProvider

            p = LMStudioProvider()
            if choice == "lmstudio" or p.health():
                llm = LMStudioDecisionModel(provider=p)
        except Exception as exc:  # noqa: BLE001
            logger.debug("LM Studio decision backend unavailable: %s", exc)
    if choice == "jevos" and systemone:
        return systemone
    if choice == "lmstudio" and llm:
        return llm
    if systemone and llm:
        return CascadeDecisionModel(
            systemone, llm, float(os.getenv("DECISION_MIN_CONFIDENCE", "0.80"))
        )
    return systemone or llm or RuleDecisionModel()
