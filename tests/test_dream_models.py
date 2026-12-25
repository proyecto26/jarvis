"""The dream cycle and the reflective agent run on the models agents.yaml names."""

import asyncio
import json
import threading
import time
import uuid
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from tests.integration import importorskip, required
from triforce.config import Config
from triforce.llm import pins
from triforce.llm import providers as providers_module
from triforce.llm import router as router_module
from triforce.llm.providers.lmstudio import LMStudioProvider

importorskip("temporalio")
from temporalio import activity, workflow  # noqa: E402
from temporalio.client import WorkflowFailureError  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from triforce.temporal.activities import (  # noqa: E402
    GeminiChatRequest,
    GeminiChatResponse,
    generate_text,
    resolve_dream_models,
)
from triforce.temporal.workflows import DreamWorkflow, DreamWorkflowInput  # noqa: E402

LOCAL, OTHER = "qwen/qwen3.8-27b", "openai/gpt-oss-20b"
PRO = "gemini-3.1-pro-preview"


class FakeLMStudio:
    def __init__(self):
        self.calls = []  # (model, messages)
        self.script = []  # text, or (status, body), or ("cut", text)

    def reply(self, body):
        self.calls.append((body["model"], body["messages"]))
        answer = self.script.pop(0) if self.script else f"idea {len(self.calls)}"
        if isinstance(answer, tuple) and answer[0] != "cut":
            return answer
        finish, text = ("length", answer[1]) if isinstance(answer, tuple) else ("stop", answer)
        return 200, {"model": body["model"], "choices": [
            {"message": {"role": "assistant", "content": text}, "finish_reason": finish}]}


@pytest.fixture
def router_on(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "on")
    monkeypatch.setattr(Config, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(Config, "MODEL_PINS_PATH", tmp_path / "model_pins.json")
    monkeypatch.setattr(router_module, "_ROUTER", None)
    monkeypatch.setenv("GOOGLE_API_KEY", "test")


def _use(monkeypatch, url):
    provider = LMStudioProvider(base_url=url)
    get = providers_module.get_provider
    fake = lambda name: provider if name == "lmstudio" else get(name)  # noqa: E731
    monkeypatch.setattr(providers_module, "get_provider", fake)
    monkeypatch.setattr(router_module, "get_provider", fake)


@pytest.fixture
def lm(monkeypatch, router_on):
    fake = FakeLMStudio()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(200, {"data": [{"id": LOCAL}, {"id": OTHER}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self._send(*fake.reply(body))

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    _use(monkeypatch, f"http://127.0.0.1:{httpd.server_port}/v1")
    yield fake
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def lm_down(monkeypatch, router_on):
    _use(monkeypatch, "http://127.0.0.1:9/v1")


class FakeGemini:
    def __init__(self):
        self.calls = []

    def activity(self):
        @activity.defn(name="generate_content")
        async def generate_content(request: GeminiChatRequest) -> GeminiChatResponse:
            self.calls.append(request)
            return GeminiChatResponse(text=f"gemini {len(self.calls)}")

        return generate_content


@pytest.fixture
async def env():
    try:
        e = await WorkflowEnvironment.start_time_skipping()
    except Exception as exc:  # pragma: no cover — no test server available offline
        if required():
            raise
        pytest.skip(f"Temporal test server unavailable: {exc}")
    async with e:
        yield e


async def _dream(env, gemini=None, **given):
    queue = f"q-{uuid.uuid4()}"
    async with Worker(env.client, task_queue=queue, workflows=[DreamWorkflow],
                      activities=[resolve_dream_models, generate_text,
                                  (gemini or FakeGemini()).activity()]):
        return await env.client.execute_workflow(
            DreamWorkflow.run, DreamWorkflowInput(**{"max_iterations": 2, **given}),
            id=queue, task_queue=queue)


async def test_a_cycle_runs_on_lm_studio(env, lm):
    gemini = FakeGemini()
    lm.script = ["a whale library", "nice", "a map of echoes", "Breakthrough detected: echoes"]
    result = await _dream(env, gemini, max_iterations=5)
    assert (result.breakthrough, result.iterations, result.final_idea) == (
        True, 2, "a map of echoes")
    assert gemini.calls == [] and [m for m, _ in lm.calls] == [LOCAL] * 4
    # Always one system and one user message, which LM Studio never cuts.
    assert all([m["role"] for m in messages] == ["system", "user"] for _, messages in lm.calls)
    assert "a whale library" in lm.calls[2][1][1]["content"]
    assert lm.calls[3][1][1]["content"] == "a map of echoes"


async def test_a_cycle_falls_back_to_gemini(env, lm_down):
    gemini = FakeGemini()
    result = await _dream(env, gemini)
    assert result.iterations == 2 and result.final_idea == "gemini 3"
    assert {c.model for c in gemini.calls} == {PRO}
    assert [c["role"] for c in gemini.calls[2].contents] == ["model", "user"]


async def test_router_off_uses_the_legacy_variables(env, lm, monkeypatch):
    monkeypatch.setattr(Config, "DANTE_ROUTER", "off")
    monkeypatch.setattr(Config, "DREAMER_MODEL", "legacy-dreamer")
    monkeypatch.setattr(Config, "JUDGE_MODEL", "legacy-judge")
    gemini = FakeGemini()
    await _dream(env, gemini, max_iterations=1)
    assert [c.model for c in gemini.calls] == ["legacy-dreamer", "legacy-judge"]
    assert lm.calls == []


async def test_a_saved_choice_reaches_the_next_cycle(env, lm):
    await _dream(env, max_iterations=1)
    pins.set_agent_model(["dreamer"], "lms-gpt-oss-20b")
    await _dream(env, max_iterations=1)
    assert [m for m, _ in lm.calls] == [LOCAL, LOCAL, OTHER, LOCAL]


async def test_a_model_given_to_the_cycle_wins(env, lm):
    gemini = FakeGemini()
    await _dream(env, gemini, max_iterations=1, dreamer_model="lms-gpt-oss-20b",
                 judge_model="gemini-unlisted")
    assert [m for m, _ in lm.calls] == [OTHER]
    assert [c.model for c in gemini.calls] == ["gemini-unlisted"]


TOO_LONG = (400, {"error": "request (5000 tokens) exceeds the available context size "
                           "(4096 tokens), try increasing it"})


@pytest.mark.parametrize("last", [TOO_LONG, ("cut", "half an id")])
async def test_a_full_context_ends_the_cycle_with_its_ideas(env, lm, last):
    lm.script = ["a whale library", "nice", last]
    result = await _dream(env, max_iterations=5)
    assert result.context_full and not result.breakthrough
    assert (result.final_idea, result.iterations, result.seeds_generated) == (
        "a whale library", 1, 1)
    assert len(lm.calls) == 3


async def test_a_context_too_small_for_the_first_prompt_fails(env, lm):
    lm.script = [TOO_LONG]
    with pytest.raises(WorkflowFailureError) as failed:
        await _dream(env)
    assert "too long" in str(failed.value.cause.cause) and len(lm.calls) == 1


async def test_a_slow_answer_sends_heartbeats(lm, monkeypatch):
    from triforce.temporal import activities

    monkeypatch.setattr(activities, "HEARTBEAT_S", 0.05)
    reply, beats, during = lm.reply, [], []

    def slow(body):
        time.sleep(1)
        during.append(len(beats))
        return reply(body)

    lm.reply = slow
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *_: beats.append(1)
    request = GeminiChatRequest(model=LOCAL, contents=[{"role": "user", "parts": [{"text": "hi"}]}])
    assert (await env.run(generate_text, "lmstudio", request)).text == "idea 1"
    assert during[0] >= 3


async def test_a_gemini_call_does_not_hold_up_other_activities(monkeypatch):
    """Heartbeats of a local answer share the event loop with it."""
    genai = importorskip("google.genai")
    from triforce.temporal.activities import generate_content

    class Client:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                time.sleep(1)
                return SimpleNamespace(candidates=[])

    monkeypatch.setattr(genai, "Client", Client)
    call = asyncio.create_task(ActivityEnvironment().run(generate_content, GeminiChatRequest()))
    turns = 0
    while not call.done():
        await asyncio.sleep(0.05)
        turns += 1
    assert (await call).text == "" and turns >= 5


async def test_only_errors_that_may_pass_are_tried_again(env, lm):
    lm.script = [(503, {}), "a whale library"]
    assert (await _dream(env, max_iterations=1)).final_idea == "a whale library"
    lm.script = [(404, {})]
    before = len(lm.calls)
    with pytest.raises(WorkflowFailureError):
        await _dream(env)
    assert len(lm.calls) == before + 1


@workflow.defn(name="DreamWorkflow")
class _OldDream:
    @workflow.run
    async def run(self, input: DreamWorkflowInput) -> None:
        await workflow.execute_activity(
            "generate_content", GeminiChatRequest(), start_to_close_timeout=timedelta(seconds=60))
        await workflow.sleep(3600)


async def test_a_cycle_from_an_older_version_does_not_hang(env, lm):
    queue, gemini = f"q-{uuid.uuid4()}", FakeGemini()
    with env.auto_time_skipping_disabled():
        async with Worker(env.client, task_queue=queue, workflows=[_OldDream],
                          activities=[gemini.activity()], max_cached_workflows=0):
            handle = await env.client.start_workflow(
                "DreamWorkflow", DreamWorkflowInput(), id=queue, task_queue=queue)
            while "timer_started_event_attributes" not in str(await handle.fetch_history()):
                await asyncio.sleep(0.1)
    async with Worker(env.client, task_queue=queue, workflows=[DreamWorkflow],
                      activities=[resolve_dream_models, generate_text, gemini.activity()]):
        with pytest.raises(WorkflowFailureError) as failed:
            await handle.result()
    assert isinstance(failed.value.cause, ApplicationError)


def test_the_reflective_agent_has_its_own_row(router_on, monkeypatch):
    from triforce.server.model_command import model_command

    monkeypatch.setattr(router_module, "provider_serves", lambda m: True)
    assert "\nreflective: lms-qwen3.8-27b (agents.yaml)" in model_command("/model")
    pins.set_agent_model(["reflective"], PRO)
    assert Config.model_for("reflective", "legacy") == PRO
    monkeypatch.setattr(Config, "DANTE_ROUTER", "off")
    assert Config.model_for("reflective", "legacy") == "legacy"
