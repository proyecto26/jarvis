"""The agent table — ``agents.yaml``: one model and an optional fallback per agent."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from triforce.llm.errors import AgentTableError
from triforce.llm.registry import Registry, _load_yaml

DEFAULT_AGENTS_YAML = Path(__file__).parent / "agents.yaml"


@dataclass(frozen=True)
class AgentModels:
    """Model ids for one agent."""

    model: str
    fallback: Optional[str] = None


def load_agent_table(registry: Registry, path: Optional[Path] = None) -> dict[str, AgentModels]:
    """Read the table. A typo raises here: ignoring it could move a local-only
    agent to the cloud."""
    path = path or DEFAULT_AGENTS_YAML
    entries = _load_yaml(path).get("agents")
    if not isinstance(entries, dict):
        raise AgentTableError(f"{path}: 'agents' must map agent names to models")
    table: dict[str, AgentModels] = {}
    for agent, entry in entries.items():
        if not isinstance(entry, dict) or not entry.get("model"):
            raise AgentTableError(f"{path}: agent {agent!r} needs a 'model'")
        unknown = set(entry) - {"model", "fallback"}
        if unknown:
            raise AgentTableError(f"{path}: agent {agent!r} has unknown keys {sorted(unknown)}")
        models = AgentModels(entry["model"], entry.get("fallback"))
        for model_id in filter(None, (models.model, models.fallback)):
            if registry.get(model_id) is None:
                raise AgentTableError(f"{path}: agent {agent!r} names {model_id!r}, "
                                      "which is not in models.yaml")
        table[agent] = models
    return table
