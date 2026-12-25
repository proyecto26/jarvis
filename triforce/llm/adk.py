"""Turns a registry model into what ADK's ``Agent(model=...)`` takes."""

from __future__ import annotations

import os
from typing import Any

from triforce.llm.types import Model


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
