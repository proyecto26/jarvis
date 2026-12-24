"""``/model`` — show and set the model of each agent from the chat.

The chat server answers it before the message reaches a responder:

    /model                              every agent with its model
    /model <agent>                      one agent and the models it may use
    /model <agent> <model-id>           set and save (``all`` for every agent)
    /model <agent> <model-id> --session set for this server run only
    /model <agent> default              back to agents.yaml
"""

from __future__ import annotations

import os
from typing import Optional

from triforce.config import Config

USAGE = ("Usage: /model, /model <agent>, /model <agent> <model-id> [--session], "
         "/model <agent> default. Use `all` for every agent.")
CHAT_JUDGE = "chat_judge"
_PROVIDERS = {"lmstudio": "LM Studio", "gemini": "Gemini"}
_SOURCES = {"table": "agents.yaml", "saved": "saved", "session": "this session",
            "fallback": "fallback"}


def is_model_command(text: str) -> bool:
    words = text.split(maxsplit=1)
    return bool(words) and words[0].lower() == "/model"


def model_command(text: str, *, simulated: bool = False) -> str:
    """The reply to a ``/model`` message. Blocking: it may probe the providers.
    ``simulated``: this connection is answered by the demo."""
    if not Config.router_enabled():
        return ("/model needs DANTE_ROUTER=on. With the router off, the DREAMER_MODEL, "
                "JUDGE_MODEL, EXECUTOR_MODEL and ROOT_MODEL variables decide. "
                "Nothing was changed.")
    words = text.split()[1:]
    session = "--session" in words
    if session:
        words.remove("--session")
    if len(words) > 2 or any(w.startswith("--") for w in words):
        return USAGE
    from triforce.llm.router import get_router

    router = get_router()
    if not words:
        return USAGE if session else _list(router)
    agent = words[0].lower()
    model_id = words[1] if len(words) == 2 else None
    if agent == CHAT_JUDGE:
        return _chat_judge_reply(model_id)
    if agent != "all" and agent not in router.agents:
        return (f"There is no agent {words[0]!r}. Agents: {', '.join(router.agents)}. "
                "Nothing was changed.")
    agents = router.agents if agent == "all" else [agent]
    if model_id is None:
        if session:
            return USAGE
        return _list(router) if agent == "all" else _show(router, agent)
    if model_id.lower() == "default":
        return USAGE if session else _clear(router, agents, simulated)
    return _set(router, agents, model_id, session, simulated)


# -- the forms ---------------------------------------------------------------


def _list(router) -> str:
    lines = [_line(router, agent) for agent in router.agents]
    lines.append(f"{CHAT_JUDGE}: {_chat_judge()} (read-only, set by DANTE_JUDGE_MODEL on the "
                 "Temporal worker)")
    lines.extend(_litellm_note(router.agents))
    from triforce.server.durablehand import chat_backend_is_durablehand

    if chat_backend_is_durablehand():
        lines.extend(["", "This chat runs DurableHand tasks on DANTE_CHAT_MODEL, which /model "
                          "does not change."])
    return "\n".join([*lines, "", USAGE])


def _show(router, agent: str) -> str:
    from triforce.llm.registry import get_registry

    local_only = router.local_only(agent)
    ids = [m.id for m in get_registry().all_models() if m.is_local or not local_only]
    note = " (local only: it has no cloud model in agents.yaml)" if local_only else ""
    return "\n".join([_line(router, agent), *_litellm_note([agent]), "",
                      f"Models it may use{note}: {', '.join(ids)}"])


def _set(router, agents: list[str], model_id: str, session: bool, simulated: bool) -> str:
    from triforce.llm import pins
    from triforce.llm.registry import get_registry
    from triforce.llm.router import provider_serves

    model = get_registry().get(model_id)
    if model is None:
        ids = ", ".join(m.id for m in get_registry().all_models())
        return f"There is no model {model_id!r}. Models: {ids}. Nothing was changed."
    if not model.is_local:
        refused = [a for a in agents if router.local_only(a)]
        if refused:
            return (f"{model.id} runs in the cloud and {', '.join(refused)} may only use local "
                    "models, because agents.yaml gives no fallback. Nothing was changed.")
    try:
        pins.set_agent_model(agents, model.id, session=session)
    except OSError as exc:
        return f"The choice could not be saved ({type(exc).__name__}). Nothing was changed."
    kept = "for this server run" if session else "saved"
    lines = [f"{', '.join(agents)}: {model.id}, {kept}."]
    if not provider_serves(model):
        lines.append(f"{_not_serving(model)} Until it does, an agent stays on its fallback.")
        lines.extend(_line(router, a) for a in agents)
    if model.is_local:
        lines.extend(_litellm_note(agents))
    lines.append(_when(agents, session, simulated))
    return "\n".join(lines)


def _clear(router, agents: list[str], simulated: bool) -> str:
    from triforce.llm import pins

    try:
        pins.clear_agent_model(agents)
    except OSError as exc:
        return f"The choice could not be removed ({type(exc).__name__}). Nothing was changed."
    return "\n".join(["Back to agents.yaml.", *(_line(router, a) for a in agents),
                      *_litellm_note(agents), _when(agents, False, simulated)])


# -- wording -----------------------------------------------------------------


def _line(router, agent: str) -> str:
    from triforce.llm.router import provider_serves

    options = router.options(agent)
    chosen, source = options[0]
    if provider_serves(chosen):
        state = "has credentials" if chosen.provider == "gemini" else "can serve it"
        return f"{agent}: {chosen.id} ({_SOURCES[source]}), {_name(chosen)} {state}"
    if len(options) == 1:
        return (f"{agent}: {chosen.id} ({_SOURCES[source]}), no fallback. "
                f"{_not_serving(chosen)}")
    return (f"{agent}: {options[1][0].id} (fallback) in place of {chosen.id} "
            f"({_SOURCES[source]}). {_not_serving(chosen)}")


def _litellm_note(agents: list[str]) -> list[str]:
    """The Executor reaches LM Studio through an optional package."""
    from triforce.llm.adk import INSTALL_LITELLM, have_litellm

    if "executor" not in agents or have_litellm():
        return []
    return ["This server does not have litellm, so its Executor cannot use LM Studio models and "
            f"stays on its fallback; {INSTALL_LITELLM}."]


def _name(model) -> str:
    return _PROVIDERS.get(model.provider, model.provider)


def _not_serving(model) -> str:
    if model.provider == "gemini":
        return "Gemini has no credentials here."
    return f"{_name(model)} does not answer or does not have {model.base_id}."


def _when(agents: list[str], session: bool, simulated: bool) -> str:
    """Only the Executor runs in this server; the rest are read by other processes."""
    from triforce.server.durablehand import chat_backend_is_durablehand

    others = [a for a in agents if a != "executor"]
    parts = []
    if "executor" in agents:
        if chat_backend_is_durablehand():
            parts.append("This chat runs DurableHand tasks on DANTE_CHAT_MODEL, so it does not "
                         "use this change.")
        elif simulated:
            parts.append("This connection is on the demo. Reload the page to try the Executor.")
        else:
            parts.append("The Executor uses it from your next message.")
    if others and session:
        parts.append(f"Not run by this chat server: {', '.join(others)}. A session choice does "
                     "not reach other processes; leave out --session to save it.")
    elif others:
        parts.append(f"Not run by this chat server: {', '.join(others)}. Other processes read "
                     "saved choices when they build their agents.")
    return " ".join(parts)


def _chat_judge() -> str:
    """As far as this process can tell: the worker reads its own environment."""
    try:
        from triforce.durablehand.judge import DEFAULT_JUDGE_MODEL as default
    except ImportError:
        default = "the worker's default"
    return os.getenv("DANTE_JUDGE_MODEL", "").strip() or default


def _chat_judge_reply(model_id: Optional[str]) -> str:
    current = f"{CHAT_JUDGE}: {_chat_judge()}, as this server sees it."
    if model_id is None:
        return f"{current} DANTE_JUDGE_MODEL on the Temporal worker decides."
    return (f"{current} /model cannot change it. Set DANTE_JUDGE_MODEL on the Temporal worker to "
            "a local model id and restart the worker. Nothing was changed.")
