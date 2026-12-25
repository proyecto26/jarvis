"""Router — picks the model for each RouteRequest from the agent table.

``agents.yaml`` names one model and an optional fallback per agent. The router
returns the model when its provider answers, the fallback otherwise, and the
model itself when the agent has no fallback. Every decision is logged via the
observability module.

Privacy contract: a ``local-only`` request never gets a cloud model. It raises
``LocalOnlyRouteFailure`` when the agent has no local one.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Optional

from triforce.llm.agent_table import AgentModels, load_agent_table
from triforce.llm.errors import LocalOnlyRouteFailure, NoCandidateError
from triforce.llm.observability import log_decision
from triforce.llm.providers import get_provider
from triforce.llm.registry import Registry, get_registry
from triforce.llm.types import Model, RouteDecision, RouteRequest

#: For an agent that is not in the table.
DEFAULT_MODEL_ID = "gemini-3.5-flash"


def _signature(request: RouteRequest) -> str:
    """Stable short hash that identifies a request shape (not the content)."""
    payload = json.dumps(
        {
            "agent": request.agent,
            "task_type": request.task_type,
            "privacy_class": request.privacy_class,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def _provider_healthy(model: Model) -> bool:
    provider = get_provider(model.provider)
    return provider is not None and provider.health(timeout_ms=200)


class Router:
    """Selects (model, adapter, provider) for each RouteRequest."""

    def __init__(
        self, registry: Optional[Registry] = None, agents_path: Optional[Path] = None
    ) -> None:
        self._registry = registry or get_registry()
        self._agents = load_agent_table(self._registry, agents_path)

    def models_for(self, agent: str) -> Optional[AgentModels]:
        """The agent's row in the table, or None."""
        return self._agents.get(agent)

    def route(self, request: RouteRequest) -> RouteDecision:
        """Resolve a single routing decision."""
        options = self._options(request)
        reasoning: list[str] = []
        if request.privacy_class == "local-only":
            allowed = [(m, why) for m, why in options if m.is_local]
            if not allowed:
                reasoning.append("no local model for a local-only request")
                log_decision(
                    request,
                    None,
                    reason="refused_cloud",
                    level="warning",
                    reasoning=reasoning,
                    candidates_considered=[m.id for m, _ in options],
                )
                raise LocalOnlyRouteFailure(
                    f"agent={request.agent} has no local model and the request is local-only"
                )
            options = allowed

        # The last option is used whether or not its provider answers.
        for depth, (model, why) in enumerate(options):
            if depth == len(options) - 1 or _provider_healthy(model):
                break
            reasoning.append(f"skip {model.id}: provider {model.provider} does not answer")
        reasoning.append(f"picked {model.id} ({why})")

        adapters = self._registry.find_adapters_for(model.id, request.task_type)
        decision = RouteDecision(
            request_signature=_signature(request),
            model=model,
            adapter=adapters[0] if adapters else None,
            provider_name=model.provider,
            reasoning=tuple(reasoning),
            candidates_considered=tuple(m.id for m, _ in options),
            fallback_depth=depth,
        )
        log_decision(request, decision, reason=why)
        return decision

    def _options(self, request: RouteRequest) -> list[tuple[Model, str]]:
        """(model, where it comes from), in the order to try them."""
        if request.forced_model_id:
            return [(self._model(request.forced_model_id), "forced")]
        row = self._agents.get(request.agent)
        if row is None:
            return [(self._model(DEFAULT_MODEL_ID), "default")]
        options = [(self._model(row.model), "table")]
        if row.fallback:
            options.append((self._model(row.fallback), "fallback"))
        return options

    def _model(self, model_id: str) -> Model:
        model = self._registry.get(model_id)
        if model is None:
            raise NoCandidateError(f"model {model_id!r} is not in the registry")
        return model


# Module-level singleton for cheap access
_ROUTER: Optional[Router] = None


def get_router() -> Router:
    global _ROUTER
    if _ROUTER is None:
        _ROUTER = Router()
    return _ROUTER
