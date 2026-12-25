"""Which model each agent gets: the table, its fallback, and the ADK wiring."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.integration import importorskip
from triforce.config import Config
from triforce.llm import LocalOnlyRouteFailure, NoCandidateError, RouteRequest
from triforce.llm import router as router_module
from triforce.llm.agent_table import AgentModels, load_agent_table
from triforce.llm.errors import AgentTableError
from triforce.llm.registry import get_registry
from triforce.llm.router import Router

AGENTS = ("root", "executor", "judge_filter", "judge_collaborator", "reflective", "dreamer",
          "consolidation")
LOCAL, OTHER_LOCAL = "lms-qwen3.8-27b", "lms-gpt-oss-20b"
FLASH, PRO = "gemini-3.5-flash", "gemini-3.1-pro-preview"


@pytest.fixture(autouse=True)
def up(monkeypatch, tmp_path):
    """Provider names that answer; decisions and choices are kept under tmp_path."""
    monkeypatch.setattr(Config, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(Config, "MODEL_PINS_PATH", tmp_path / "model_pins.json")
    answering = {"lmstudio", "gemini"}
    monkeypatch.setattr(router_module, "provider_serves", lambda m: m.provider in answering)
    return answering


def _table(tmp_path, text):
    path = tmp_path / "agents.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _route(router, agent, **kw):
    return router.route(RouteRequest(agent=agent, **kw)).model.id


# -- the table ----------------------------------------------------------------


def test_shipped_table_starts_every_agent_on_one_local_model():
    table = load_agent_table(get_registry())
    assert set(table) == set(AGENTS)
    assert {row.model for row in table.values()} == {LOCAL}
    assert {a for a, row in table.items() if row.fallback == PRO} == {
        "dreamer", "judge_collaborator", "reflective"}
    assert all(row.fallback in (FLASH, PRO) for row in table.values())


@pytest.mark.parametrize("text", [
    "", "agents: [executor]", "agents: {executor: {}}", "agents: {executor: {model: nope}}",
    f"agents: {{executor: {{model: {LOCAL}, fallback: nope}}}}",
    f"agents: {{executor: {{model: {LOCAL}, falback: {FLASH}}}}}",
])
def test_a_wrong_table_is_an_error(tmp_path, text):
    with pytest.raises(AgentTableError):
        load_agent_table(get_registry(), _table(tmp_path, text))


# -- the router ---------------------------------------------------------------


@pytest.mark.parametrize("agent", AGENTS)
def test_the_fallback_is_used_only_when_the_provider_is_down(up, agent):
    router = Router()
    assert _route(router, agent) == LOCAL
    up.discard("lmstudio")
    assert _route(router, agent) == router.models_for(agent).fallback


def test_an_agent_without_a_fallback_keeps_its_model(up, tmp_path):
    router = Router(agents_path=_table(tmp_path, f"agents: {{executor: {{model: {LOCAL}}}}}"))
    assert router.models_for("executor") == AgentModels(LOCAL)
    up.clear()
    assert _route(router, "executor") == LOCAL


def test_an_agent_that_is_not_in_the_table_gets_the_default():
    assert _route(Router(), "someone") == FLASH


def test_a_local_only_request_never_gets_a_cloud_model(up, tmp_path):
    router = Router(agents_path=_table(
        tmp_path, f"agents: {{a: {{model: {LOCAL}, fallback: {FLASH}}}, "
                  f"b: {{model: {FLASH}, fallback: {PRO}}}, "
                  f"c: {{model: {FLASH}, fallback: {LOCAL}}}}}"))
    up.discard("lmstudio")
    assert _route(router, "a", privacy_class="local-only") == LOCAL
    assert _route(router, "c", privacy_class="local-only") == LOCAL
    for request in ({"agent": "b"}, {"agent": "someone"},
                    {"agent": "a", "forced_model_id": FLASH}):
        with pytest.raises(LocalOnlyRouteFailure):
            router.route(RouteRequest(privacy_class="local-only", **request))


def test_forced_model():
    assert _route(Router(), "executor", forced_model_id=OTHER_LOCAL) == OTHER_LOCAL
    with pytest.raises(NoCandidateError):
        _route(Router(), "executor", forced_model_id="nope")


def test_the_decision_log_says_where_the_model_came_from(up, tmp_path):
    router = Router()
    router.route(RouteRequest(agent="executor"))
    up.discard("lmstudio")
    router.route(RouteRequest(agent="executor"))
    router.route(RouteRequest(agent="someone"))
    log, = (tmp_path / "journal" / "llm-routing").glob("*.jsonl")
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(r["reason"], r["model_id"], r["fallback_depth"]) for r in rows] == [
        ("table", LOCAL, 0), ("fallback", FLASH, 1), ("default", FLASH, 0)]


# -- Config -------------------------------------------------------------------


@pytest.fixture
def router_on(monkeypatch):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "on")
    monkeypatch.setattr(router_module, "_ROUTER", None)


def _use_table(monkeypatch, tmp_path, text):
    monkeypatch.setattr(router_module, "_ROUTER", Router(agents_path=_table(tmp_path, text)))


def test_router_off_returns_the_legacy_model(monkeypatch):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "off")
    monkeypatch.setattr(router_module, "get_router", lambda: pytest.fail("router was used"))
    assert Config.model_for("executor", "legacy") == "legacy"
    assert Config.gemini_model_for("executor", "legacy") == "legacy"


def test_a_gemini_agent_gets_the_model_name(up, router_on):
    up.discard("lmstudio")
    assert Config.model_for("dreamer", "legacy") == PRO


@pytest.mark.parametrize("model_id,name", [(LOCAL, "openai/qwen/qwen3.8-27b"),
                                           (OTHER_LOCAL, "openai/openai/gpt-oss-20b")])
def test_an_lm_studio_agent_gets_a_litellm_model(monkeypatch, tmp_path, router_on, model_id, name):
    importorskip("litellm")
    from google.adk.models.lite_llm import LiteLlm

    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://host:9/v1")
    _use_table(monkeypatch, tmp_path, f"agents: {{executor: {{model: {model_id}}}}}")
    model = Config.model_for("executor", "legacy")
    assert isinstance(model, LiteLlm) and model.model == name
    assert model._additional_args["api_base"] == "http://host:9/v1"


def test_without_litellm_only_an_agent_with_a_fallback_uses_the_cloud(
        monkeypatch, tmp_path, router_on):
    monkeypatch.setitem(__import__("sys").modules, "litellm", None)
    assert Config.model_for("executor", "legacy") == FLASH
    _use_table(monkeypatch, tmp_path, f"agents: {{executor: {{model: {LOCAL}}}}}")
    with pytest.raises(RuntimeError, match="--extra lmstudio"):
        Config.model_for("executor", "legacy")


def test_the_durable_loop_gets_a_gemini_name_or_nothing(monkeypatch, tmp_path, router_on):
    assert Config.gemini_model_for("executor", "legacy") == FLASH
    _use_table(monkeypatch, tmp_path, f"agents: {{executor: {{model: {LOCAL}}}}}")
    assert Config.gemini_model_for("executor", "legacy") is None


async def test_a_local_only_executor_is_not_escalated_to_the_cloud(
        monkeypatch, tmp_path, router_on):
    from triforce.temporal import client
    from triforce.tools.temporal_tools import escalate_to_durable_workflow

    async def never(**kw):
        pytest.fail("the durable loop was started")

    class Context:
        state: dict = {}

    monkeypatch.setattr(client, "run_awake_workflow", never)
    _use_table(monkeypatch, tmp_path, f"agents: {{executor: {{model: {LOCAL}}}}}")
    assert (await escalate_to_durable_workflow("x", Context()))["status"] == "unavailable"


@pytest.mark.parametrize("router,model,available", [
    ("on", object(), True), ("on", FLASH, False), ("off", object(), False)])
def test_the_chat_needs_no_gemini_key_when_the_executor_is_local(
        monkeypatch, router, model, available):
    from triforce.server import executor

    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                 "DANTE_FORCE_SIMULATED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Config, "DANTE_ROUTER", router)
    monkeypatch.setattr(Config, "model_for", lambda agent, fallback: model)
    assert executor.executor_available() is available


def test_the_chat_does_not_show_the_models_thoughts():
    from google.genai import types

    from triforce.server.executor import RealExecutorResponder

    event = type("E", (), {"content": types.Content(role="model", parts=[
        types.Part(text="The user wants a greeting.", thought=True), types.Part(text="Hello")])})
    assert RealExecutorResponder._event_text(event) == "Hello"


# -- a real ADK agent on a fake OpenAI-compatible server -----------------------


@pytest.fixture
def server():
    """Asks for the tool first, then answers with what the tool returned."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            results = [m for m in body["messages"] if m["role"] == "tool"]
            if results:
                message = {"role": "assistant", "content": f"It says {results[-1]['content']}"}
            else:
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "c1", "type": "function",
                    "function": {"name": "read_gauge", "arguments": '{"name": "oil"}'}}]}
            reply = json.dumps({
                "id": "r", "object": "chat.completion", "created": 0, "model": body["model"],
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "stop" if results else "tool_calls"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/v1", seen
    httpd.shutdown()
    httpd.server_close()


async def test_an_adk_agent_calls_a_tool_through_lm_studio(monkeypatch, server, router_on):
    importorskip("litellm")
    from google.adk.agents import Agent
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    url, seen = server
    monkeypatch.setenv("LMSTUDIO_BASE_URL", url)
    calls = []

    def read_gauge(name: str) -> dict:
        """Read a gauge."""
        calls.append(name)
        return {"value": 42}

    agent = Agent(name="executor", model=Config.model_for("executor", "legacy"),
                  tools=[read_gauge])
    runner = InMemoryRunner(agent=agent, app_name="t")
    session = await runner.session_service.create_session(app_name="t", user_id="u")
    text = ""
    async for event in runner.run_async(
            user_id="u", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="oil?")])):
        text += "".join(p.text or "" for p in (event.content.parts if event.content else []))
    assert calls == ["oil"] and "42" in text
    assert [b["model"] for b in seen] == ["qwen/qwen3.8-27b"] * 2
    assert seen[0]["tools"][0]["function"]["name"] == "read_gauge"
