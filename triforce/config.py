"""Environment-based configuration for the Trinity agents.

Loaded once at import time. Per-component sub-modules (e.g. the Temporal
worker) re-read these values from os.getenv so they pick up runtime overrides.
"""

import logging
import os
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).parent.parent


class Config:
    """Central configuration — model, path, Temporal, and memory settings."""

    # --- Trinity model selection while DANTE_ROUTER is off ---
    DREAMER_MODEL: str = os.getenv("DREAMER_MODEL", "gemini-3.1-pro-preview")
    JUDGE_MODEL: str = os.getenv("JUDGE_MODEL", "gemini-3.5-flash")
    EXECUTOR_MODEL: str = os.getenv("EXECUTOR_MODEL", "gemini-3.5-flash")
    ROOT_MODEL: str = os.getenv("ROOT_MODEL", "gemini-3.5-flash")

    # --- Paths ---
    JOURNAL_DIR: Path = PROJECT_ROOT / "journal"
    BELIEFS_PATH: Path = PROJECT_ROOT / "memory" / "judge_beliefs.json"
    KNOWLEDGE_DIR: Path = PROJECT_ROOT / "knowledge"

    # --- Temporal durability layer ---
    TEMPORAL_ADDRESS: str = os.getenv("TEMPORAL_ADDRESS", "localhost:7233")
    TEMPORAL_NAMESPACE: str = os.getenv("TEMPORAL_NAMESPACE", "default")
    TEMPORAL_TASK_QUEUE: str = os.getenv("TEMPORAL_TASK_QUEUE", "jarvis-trinity")
    DREAM_INTERVAL_HOURS: int = int(os.getenv("DREAM_INTERVAL_HOURS", "6"))
    CONSOLIDATION_HOUR_UTC: int = int(os.getenv("CONSOLIDATION_HOUR_UTC", "3"))
    # Accumulated judgment importance (sum of action_weights) that triggers a
    # reflection pass ahead of the nightly schedule (Stanford generative-agents
    # pattern).
    REFLECTION_IMPORTANCE_THRESHOLD: int = int(
        os.getenv("REFLECTION_IMPORTANCE_THRESHOLD", "15")
    )

    # --- Memory backend selection ---
    # Embedding backend used by triforce/memory/episodic.py.
    # Options: "sentence-transformers" (default — local, MiniLM-L6-v2),
    #          "gemini" (cloud fallback).
    EMBEDDING_BACKEND: str = os.getenv("EMBEDDING_BACKEND", "sentence-transformers")
    EPISODIC_DB_PATH: Path = Path(
        os.getenv("EPISODIC_DB_PATH", str(PROJECT_ROOT / "memory" / "episodic.db"))
    )

    # --- LLM Router ---
    # When "off", agents use the DREAMER_MODEL / JUDGE_MODEL / EXECUTOR_MODEL /
    # ROOT_MODEL env vars. Any other value uses triforce/llm/agents.yaml.
    DANTE_ROUTER: str = os.getenv("DANTE_ROUTER", "off")

    # --- Durable Awake escalation (opt-in) ---
    # When "off" (default) every Executor turn runs in-process via ADK — the
    # working chat path is byte-identical to before this flag existed. When on,
    # the Executor is additionally offered the escalate_to_durable_workflow tool
    # so a high-weight (action_weight >= 4) or long-running task can be handed to
    # the durable Temporal AwakeWorkflow. Escalation still degrades gracefully
    # when Temporal is unreachable — the Executor keeps working in-process.
    DANTE_DURABLE_AWAKE: str = os.getenv("DANTE_DURABLE_AWAKE", "off")

    @classmethod
    def router_enabled(cls) -> bool:
        return cls.DANTE_ROUTER.lower() not in ("off", "0", "false", "no", "")

    @classmethod
    def durable_awake_enabled(cls) -> bool:
        return cls.DANTE_DURABLE_AWAKE.lower() not in ("off", "0", "false", "no", "")

    @classmethod
    def model_for(cls, agent: str, fallback: str) -> Any:
        """What ADK's ``Agent(model=...)`` takes for this agent.

        With ``DANTE_ROUTER=off`` (default) this is ``fallback``. Otherwise the
        router picks from ``triforce/llm/agents.yaml``: a model name for Gemini, a
        ``LiteLlm`` for LM Studio. Errors in that table are raised, because
        guessing a model could send a local-only agent to the cloud.
        """
        if not cls.router_enabled():
            return fallback
        from triforce.llm import RouteRequest
        from triforce.llm.adk import adk_model
        from triforce.llm.router import get_router

        router = get_router()
        model = router.route(RouteRequest(agent=agent)).model
        try:
            return adk_model(model)
        except ImportError as exc:
            install = "install the extra with `uv sync --extra lmstudio`"
            row = router.models_for(agent)
            if row is None or not row.fallback or row.fallback == model.id:
                raise RuntimeError(f"agent {agent!r} runs on {model.id}, which needs "
                                   f"litellm; {install}") from exc
            logging.getLogger(__name__).warning(
                "litellm is missing, so agent %s uses its fallback %s; %s",
                agent, row.fallback, install,
            )
            return adk_model(router.route(
                RouteRequest(agent=agent, forced_model_id=row.fallback)).model)

    @classmethod
    def gemini_model_for(cls, agent: str, fallback: str) -> Optional[str]:
        """The Gemini model name for code that only speaks Gemini (the durable
        AwakeWorkflow). None when the table keeps this agent off the cloud."""
        if not cls.router_enabled():
            return fallback
        from triforce.llm.registry import get_registry
        from triforce.llm.router import DEFAULT_MODEL_ID, get_router

        row = get_router().models_for(agent)
        for model_id in (row.model, row.fallback) if row else (DEFAULT_MODEL_ID,):
            model = get_registry().get(model_id) if model_id else None
            if model is not None and model.provider == "gemini":
                return model.base_id
        return None
