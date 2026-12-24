"""Model choices made with ``/model``, which outrank ``agents.yaml``.

A saved choice lives in ``memory/model_pins.json`` and survives restarts. A
session choice lives in this process only and outranks a saved one.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from triforce.config import Config

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_SESSION: dict[str, str] = {}


def _path() -> Path:
    return Config.MODEL_PINS_PATH


def saved_pins() -> dict[str, str]:
    """agent -> model id. A missing or unreadable file means no choices."""
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        return {agent: entry["model_id"] for agent, entry in data.items()
                if isinstance(entry["model_id"], str)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("ignoring %s: %s", _path(), type(exc).__name__)
        return {}


def session_pins() -> dict[str, str]:
    return dict(_SESSION)


def set_agent_model(agents: list[str], model_id: str, *, session: bool = False) -> None:
    """Choose ``model_id`` for each agent. A saved choice replaces a session one,
    which would otherwise hide it. Raises ``OSError`` with nothing changed."""
    with _LOCK:
        if session:
            _SESSION.update(dict.fromkeys(agents, model_id))
            return
        _save({**_read_entries(), **{agent: _entry(model_id) for agent in agents}})
        for agent in agents:
            _SESSION.pop(agent, None)


def clear_agent_model(agents: list[str]) -> None:
    """Drop the saved and session choices. Raises ``OSError`` with nothing changed."""
    with _LOCK:
        entries = _read_entries()
        kept = {agent: entry for agent, entry in entries.items() if agent not in agents}
        if kept != entries:
            _save(kept)
        for agent in agents:
            _SESSION.pop(agent, None)


def _entry(model_id: str) -> dict:
    return {"model_id": model_id,
            "set_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _read_entries() -> dict:
    pins = saved_pins()  # validated; keeps an unreadable file from failing a write
    if not pins:
        return {}
    data = json.loads(_path().read_text(encoding="utf-8"))
    return {agent: data[agent] for agent in pins}


def _save(entries: dict) -> None:
    from triforce.memory.okf import _atomic_write

    _atomic_write(_path(), json.dumps(entries, indent=2, sort_keys=True) + "\n")
