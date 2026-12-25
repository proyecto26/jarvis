"""``/model``: the command, the precedence of its choices, and the live Executor."""

import asyncio
import json
import sys
import types

import pytest

from tests.integration import importorskip
from triforce.config import Config
from triforce.llm import RouteRequest, pins
from triforce.llm import router as router_module
from triforce.llm.providers.lmstudio import LMStudioProvider
from triforce.llm.router import Router
from triforce.server import model_command as module
from triforce.server.model_command import USAGE, is_model_command, model_command

TABLE, OTHER, EDGE = "lms-qwen3.8-27b", "lms-gpt-oss-20b", "lms-nemotron-3-nano-4b"
FLASH, PRO = "gemini-3.5-flash", "gemini-3.1-pro-preview"


@pytest.fixture(autouse=True)
def served(monkeypatch, tmp_path):
    """Router on, choices under tmp_path. Holds the model ids that can be served."""
    monkeypatch.setattr(Config, "DANTE_ROUTER", "on")
    monkeypatch.setattr(Config, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(Config, "MODEL_PINS_PATH", tmp_path / "memory" / "model_pins.json")
    monkeypatch.setattr(router_module, "_ROUTER", None)
    monkeypatch.delenv("DANTE_CHAT_BACKEND", raising=False)
    monkeypatch.delenv("DANTE_JUDGE_MODEL", raising=False)
    pins._SESSION.clear()
    ids = {TABLE, OTHER, EDGE, FLASH, PRO}
    monkeypatch.setattr(router_module, "provider_serves", lambda m: m.id in ids)
    yield ids
    pins._SESSION.clear()


def _route(agent="executor"):
    d = router_module.get_router().route(RouteRequest(agent=agent))
    return d.model.id


def _restart(monkeypatch):
    pins._SESSION.clear()
    monkeypatch.setattr(router_module, "_ROUTER", None)


def _local_only(monkeypatch, tmp_path, agent="dreamer"):
    path = tmp_path / "agents.yaml"
    path.write_text(f"agents: {{executor: {{model: {TABLE}, fallback: {FLASH}}}, "
                    f"{agent}: {{model: {TABLE}}}}}", encoding="utf-8")
    monkeypatch.setattr(router_module, "_ROUTER", Router(agents_path=path))


# -- what counts as the command ------------------------------------------------


@pytest.mark.parametrize("text,yes", [
    ("/model", True), ("  /MODEL executor", True), ("/model\nexecutor", True),
    ("/models", False), ("what does /model do?", False), ("", False), ("model", False)])
def test_is_model_command(text, yes):
    assert is_model_command(text) is yes


# -- set, reset, precedence ----------------------------------------------------


def test_a_saved_choice_survives_a_restart_and_default_removes_it(monkeypatch):
    assert f"{OTHER}, saved" in model_command(f"/model executor {OTHER}")
    _restart(monkeypatch)
    assert _route() == OTHER and _route("dreamer") == TABLE
    entry = json.loads(Config.MODEL_PINS_PATH.read_text(encoding="utf-8"))["executor"]
    assert entry["model_id"] == OTHER and entry["set_at"]
    assert TABLE in model_command("/model executor default")
    assert _route() == TABLE and "executor" not in pins.saved_pins()


def test_a_session_choice_saves_nothing_and_outranks_a_saved_one(monkeypatch):
    model_command(f"/model executor {OTHER}")
    model_command(f"/model executor {EDGE} --session")
    assert _route() == EDGE and pins.saved_pins() == {"executor": OTHER}
    _restart(monkeypatch)
    assert _route() == OTHER


def test_saving_replaces_a_session_choice():
    model_command(f"/model executor {EDGE} --session")
    model_command(f"/model executor {OTHER}")
    assert _route() == OTHER


def test_default_also_drops_a_session_choice():
    model_command(f"/model executor {EDGE} --session")
    model_command("/model executor default")
    assert _route() == TABLE


def test_all_sets_and_resets_every_agent():
    agents = router_module.get_router().agents
    model_command(f"/model all {OTHER}")
    assert {_route(a) for a in agents} == {OTHER}
    model_command("/model all default")
    assert {_route(a) for a in agents} == {TABLE} and pins.saved_pins() == {}


def test_the_decision_log_says_where_the_model_came_from(served, tmp_path):
    _route()
    model_command(f"/model executor {OTHER}")
    _route()
    model_command(f"/model executor {EDGE} --session")
    _route()
    served.discard(EDGE)
    _route()
    log, = (tmp_path / "journal" / "llm-routing").glob("*.jsonl")
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(r["reason"], r["model_id"]) for r in rows] == [
        ("table", TABLE), ("saved", OTHER), ("session", EDGE), ("fallback", FLASH)]


# -- replies ---------------------------------------------------------------------


def test_the_list_shows_every_agent_and_the_source(served):
    model_command(f"/model dreamer {OTHER}")
    model_command(f"/model judge_filter {EDGE} --session")
    served.discard(TABLE)
    reply = model_command("/model")
    assert f"dreamer: {OTHER} (saved)" in reply
    assert f"judge_filter: {EDGE} (this session)" in reply
    assert f"executor: {FLASH} (fallback) in place of {TABLE} (agents.yaml)" in reply
    assert all(f"{a}: " in reply for a in router_module.get_router().agents)
    assert "chat_judge: " in reply and "read-only" in reply
    assert model_command("/model all") == reply


def test_one_agent_shows_the_models_it_may_use(monkeypatch, tmp_path):
    assert FLASH in model_command("/model executor").split("may use")[1]
    _local_only(monkeypatch, tmp_path)
    allowed = model_command("/model dreamer").split("may use")[1]
    assert OTHER in allowed and "gemini" not in allowed


def test_a_model_that_cannot_be_served_is_saved_and_the_fallback_explained(served):
    served.discard(OTHER)
    reply = model_command(f"/model executor {OTHER}")
    assert "saved" in reply and "stays on its fallback" in reply
    assert f"{FLASH} (fallback)" in reply and _route() == FLASH
    served.add(OTHER)
    assert _route() == OTHER


@pytest.mark.parametrize("command,says", [
    (f"/model nobody {OTHER}", "judge_collaborator"), ("/model executor nope", EDGE),
    ("/model executor a b", USAGE), ("/model --session", USAGE),
    ("/model executor --session", USAGE), ("/model executor default --session", USAGE),
    (f"/model executor {OTHER} --sesion", USAGE), (f"/model chat_judge {OTHER}",
                                                   "DANTE_JUDGE_MODEL")])
def test_errors_change_nothing(command, says):
    assert says in model_command(command)
    assert pins.saved_pins() == {} and pins.session_pins() == {}


@pytest.mark.parametrize("agent", ["dreamer", "all"])
def test_a_local_only_agent_refuses_a_cloud_model(monkeypatch, tmp_path, agent):
    _local_only(monkeypatch, tmp_path)
    assert "Nothing was changed" in model_command(f"/model {agent} {FLASH}")
    assert pins.saved_pins() == {}
    # The file may be older than the table: the router checks again.
    pins.set_agent_model(["dreamer", "executor"], FLASH)
    assert _route("dreamer") == TABLE and _route("executor") == FLASH


@pytest.mark.parametrize("command", ["/model", f"/model executor {OTHER}", "/model x"])
def test_router_off(monkeypatch, command):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "off")
    assert "DANTE_ROUTER=on" in model_command(command)
    assert not Config.MODEL_PINS_PATH.exists()


def test_the_chat_judge_is_read_from_its_own_settings(monkeypatch):
    fake = types.ModuleType("triforce.durablehand.judge")
    fake.DEFAULT_JUDGE_MODEL = "lms-default"
    monkeypatch.setitem(sys.modules, "triforce.durablehand.judge", fake)
    assert "chat_judge: lms-default" in model_command("/model")
    monkeypatch.setenv("DANTE_JUDGE_MODEL", EDGE)
    assert f"chat_judge: {EDGE}" in model_command("/model chat_judge")
    monkeypatch.setitem(sys.modules, "triforce.durablehand.judge", None)
    monkeypatch.delenv("DANTE_JUDGE_MODEL")
    assert "worker" in model_command("/model chat_judge")


def test_durablehand_chats_say_that_their_model_is_separate(monkeypatch):
    monkeypatch.setenv("DANTE_CHAT_BACKEND", "durablehand")
    assert "DANTE_CHAT_MODEL" in model_command("/model")


# -- the file ----------------------------------------------------------------------


@pytest.mark.parametrize("content", ["{", "[]", '{"executor": 3}', '{"executor": {}}',
                                     '{"executor": {"model_id": "gone"}}', "\ufffd"])
def test_a_broken_or_outdated_file_is_ignored(content):
    Config.MODEL_PINS_PATH.parent.mkdir(parents=True)
    Config.MODEL_PINS_PATH.write_text(content, encoding="utf-8")
    assert _route() == TABLE
    model_command(f"/model executor {OTHER}")
    assert _route() == OTHER


def test_a_failed_write_changes_nothing(monkeypatch):
    model_command(f"/model executor {EDGE} --session")

    def full(path, content):
        raise OSError("disk full")

    monkeypatch.setattr("triforce.memory.okf._atomic_write", full)
    assert "could not be saved" in model_command(f"/model executor {OTHER}")
    assert _route() == EDGE


# -- LM Studio knows the model ---------------------------------------------------------


@pytest.mark.parametrize("body,has", [
    ({"data": [{"id": "mine"}]}, False), ({"data": [{"id": "a/b"}]}, True),
    ({"data": []}, True), ({"odd": 1}, True)])
def test_has_model(monkeypatch, body, has):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(
        200, json=body, request=httpx.Request("GET", url)))
    provider = LMStudioProvider("http://host/v1")
    assert provider.health() and provider.has_model("a/b") is has


# -- the chat ------------------------------------------------------------------------


@pytest.fixture
def responder(monkeypatch):
    importorskip("litellm")
    from triforce.server.executor import RealExecutorResponder

    return RealExecutorResponder


def _model(r):
    asyncio.run(r._follow_model())
    model = r._agent.model
    return model if isinstance(model, str) else model.model


def test_the_executor_follows_the_choice_on_every_connection(responder):
    one, two = responder(), responder()
    assert _model(one) == "openai/qwen/qwen3.8-27b"
    running = one._agent.model
    model_command(f"/model executor {OTHER}")
    assert _model(two) == "openai/openai/gpt-oss-20b"
    assert one._agent.model is running  # untouched until its own next message
    assert _model(one) == "openai/openai/gpt-oss-20b"
    model_command("/model executor default")
    assert _model(one) == "openai/qwen/qwen3.8-27b"


def test_a_failed_probe_does_not_move_a_conversation_to_the_cloud(responder, served):
    r = responder()
    _model(r)
    served.discard(TABLE)
    assert _model(r) == "openai/qwen/qwen3.8-27b"
    late = responder()
    assert _model(late) == FLASH  # a new connection starts on the fallback
    served.add(TABLE)
    assert _model(late) == "openai/qwen/qwen3.8-27b"  # and leaves it again


def test_router_off_leaves_the_executor_alone(responder, monkeypatch):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "off")
    r = responder()
    before = r._agent.model
    asyncio.run(r._follow_model())
    assert r._agent.model is before


def test_the_command_is_answered_by_the_server(monkeypatch):
    importorskip("fastapi")
    importorskip("httpx")
    from fastapi.testclient import TestClient

    from triforce.server import app

    class Never:
        async def stream(self, text, cancel: asyncio.Event):
            pytest.fail("the message reached the responder")
            yield ""

    monkeypatch.setattr(app, "build_responder", lambda: (Never(), False))
    monkeypatch.setattr(app, "LISTENING_BEAT_S", 0)
    with TestClient(app.create_app()).websocket_connect("/ws") as ws:
        ws.send_json({"v": 1, "type": "chat.send", "id": "1", "text": f"/model executor {OTHER}"})
        text = ""
        while (frame := ws.receive_json())["type"] != "chat.complete":
            assert frame["type"] != "error", frame
            text += frame.get("delta", "") or frame.get("text", "")
    assert OTHER in text and _route() == OTHER
    assert module.model_command("/model executor default")


def test_a_cancelled_message_cannot_switch_the_model_of_the_next_one(responder, monkeypatch):
    """Cancelling does not stop the thread that was resolving the model."""
    import threading

    from triforce.llm import adk

    r = responder()
    asyncio.run(r._follow_model())
    release, started, finished = threading.Event(), threading.Event(), threading.Event()
    real = adk.agent_model

    def slow(agent):
        result = real(agent)
        started.set()
        release.wait(5)
        finished.set()
        return result

    async def scenario():
        model_command(f"/model executor {EDGE}")
        monkeypatch.setattr(adk, "agent_model", slow)
        cancelled = asyncio.create_task(r._follow_model())
        await asyncio.to_thread(started.wait, 5)
        cancelled.cancel()
        await asyncio.wait({cancelled})
        monkeypatch.setattr(adk, "agent_model", real)
        model_command(f"/model executor {OTHER}")
        await r._follow_model()
        release.set()
        await asyncio.to_thread(finished.wait, 5)
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert r._agent.model.model == "openai/openai/gpt-oss-20b"


def test_choosing_the_model_in_use_is_logged_without_leaving_it(responder, served, tmp_path):
    r = responder()
    asyncio.run(r._follow_model())
    model_command(f"/model executor {TABLE} --session")
    served.discard(TABLE)  # a failed probe must not move the conversation
    asyncio.run(r._follow_model())
    asyncio.run(r._follow_model())
    log, = (tmp_path / "journal" / "llm-routing").glob("*.jsonl")
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(x["reason"], x["model_id"]) for x in rows if x["agent"] == "executor"][-2:] == [
        ("table", TABLE), ("session", TABLE)]


# -- credentials and the optional extra ----------------------------------------------


@pytest.mark.parametrize("env,ready", [
    ({}, False), ({"GOOGLE_API_KEY": "x"}, True), ({"GEMINI_API_KEY": "x"}, True),
    ({"GOOGLE_GENAI_USE_VERTEXAI": "true", "GOOGLE_CLOUD_PROJECT": "p"}, True)])
def test_gemini_accepts_the_credentials_the_chat_accepts(monkeypatch, env, ready):
    from triforce.llm.providers.gemini import GeminiProvider
    from triforce.server.executor import _have_gemini_credentials

    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                 "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert GeminiProvider().health() is ready is _have_gemini_credentials()


def test_without_litellm_the_fallback_is_announced_and_logged(monkeypatch, tmp_path):
    from triforce.llm.adk import agent_model

    monkeypatch.setitem(sys.modules, "litellm", None)
    monkeypatch.setitem(sys.modules, "google.adk.models.lite_llm", None)
    for command in (f"/model executor {OTHER}", "/model"):
        assert "uv sync --extra lmstudio" in model_command(command)
    assert "lmstudio" not in model_command(f"/model executor {FLASH}")
    model_command(f"/model executor {OTHER}")
    assert agent_model("executor")[1] == FLASH
    log, = (tmp_path / "journal" / "llm-routing").glob("*.jsonl")
    last = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert (last["reason"], last["model_id"]) == ("fallback", FLASH)


@pytest.mark.parametrize("command", ["/model executor", "/model executor default",
                                     "/model all default", f"/model executor {OTHER}", "/model"])
def test_every_reply_about_the_executor_mentions_a_missing_litellm(monkeypatch, command):
    monkeypatch.setitem(sys.modules, "litellm", None)
    assert "uv sync --extra lmstudio" in model_command(command)
    assert "lmstudio" not in model_command("/model dreamer default")


@pytest.mark.parametrize("command", [f"/model executor {OTHER}", "/model executor default"])
def test_the_reply_promises_the_next_message_only_when_it_holds(monkeypatch, command):
    assert "next message" in model_command(command)
    demo = model_command(command, simulated=True)
    assert "next message" not in demo and "Reload" in demo
    monkeypatch.setenv("DANTE_CHAT_BACKEND", "durablehand")
    task = model_command(command)
    assert "next message" not in task and "DANTE_CHAT_MODEL" in task
