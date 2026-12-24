"""Turns a registry model into what ADK's ``Agent(model=...)`` takes."""

from __future__ import annotations

import logging
import os
from typing import Any

from triforce.llm.types import Model, RouteRequest

logger = logging.getLogger(__name__)


def adk_model(model: Model) -> Any:
    """The model name for Gemini, a ``LiteLlm`` for LM Studio.

    Raises ``ImportError`` when the ``lmstudio`` extra is not installed.
    """
    if model.provider != "lmstudio":
        return model.base_id

    # Without this, importing litellm downloads a price list from GitHub.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm  # noqa: F401 — ADK imports it lazily, so check it here
    from google.adk.models.lite_llm import LiteLlm

    from triforce.llm.providers.lmstudio import DEFAULT_LMSTUDIO_BASE_URL

    return LiteLlm(
        model=f"openai/{model.base_id}",
        api_base=os.getenv("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_BASE_URL,
        api_key=os.getenv("LMSTUDIO_API_KEY") or "lm-studio",
    )


def agent_model(agent: str) -> tuple[Model, Any]:
    """The registry model the router picks for ``agent``, and its ADK form."""
    from triforce.llm.router import get_router

    router = get_router()
    model = router.route(RouteRequest(agent=agent)).model
    try:
        return model, adk_model(model)
    except ImportError as exc:
        install = "install the extra with `uv sync --extra lmstudio`"
        row = router.models_for(agent)
        if row is None or not row.fallback or row.fallback == model.id:
            raise RuntimeError(f"agent {agent!r} runs on {model.id}, which needs "
                               f"litellm; {install}") from exc
        logger.warning("litellm is missing, so agent %s uses its fallback %s; %s",
                       agent, row.fallback, install)
        model = router.route(RouteRequest(agent=agent, forced_model_id=row.fallback)).model
        return model, adk_model(model)
