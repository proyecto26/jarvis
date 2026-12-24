"""DurableHand core + workflow (mocked activities, Temporal time-skipping env)."""

import asyncio
import os
import uuid
from datetime import timedelta

import pytest

from triforce.durablehand.core import (
    MAX_MEMORY_NOTES,
    Budget,
    Meter,
    apply_memory_op,
    build_system_prompt,
    clamp_timeout,
    profile_for,
    render_messages,
    truncate_middle,
)
from triforce.temporal.activities import classify_gemini_error


class TestMeter:
    def test_accumulates_and_costs(self):
        m = Meter(cost_per_1k=0.002, started_at=0)
        m.record({"input": 1000, "output": 500, "cached": 200})
        m.record({"input": 2000, "output": 0})
        assert m.total.input == 3000 and m.total.cached == 200
        assert m.usd == pytest.approx(0.007)
        line = m.status_line(now=120, context_window=8000)
        assert line.startswith("[harness] turn 2 | context 2000/8000 tokens")
        assert "2.0 min elapsed" in line

    def test_unknown_usage_flagged(self):
        m = Meter()
        m.record(None)
        assert "unmetered" in m.status_line(now=0)

    def test_budgets(self):
        m = Meter(cost_per_1k=1.0, started_at=0)
        assert m.exceeded(Budget(max_turns=1), now=0) is None
        m.record({"input": 1000})
        assert "turn" in m.exceeded(Budget(max_turns=1), now=0)
        assert "cost" in m.exceeded(Budget(max_turns=9, max_usd=0.5), now=0)
        assert "time" in m.exceeded(Budget(max_turns=9, max_minutes=1), now=61)


class TestProfiles:
    def test_tier_routing(self):
        assert profile_for(["tier:cloud"]) == "freehand"
        assert profile_for(["tier:local", "role:deep"]) == "freehand"
        assert profile_for(["tier:local", "role:fast"]) == "scaffold"
        assert profile_for(["tier:cloud"], override="scaffold") == "scaffold"

    def test_prompts_render_memory(self):
        p = build_system_prompt("freehand", {"goal": "x"}, "bash", "/w")
        assert "Nothing else is decided" in p and "- goal: x" in p
        assert "PLAN" in build_system_prompt("scaffold", {}, "bash", "/w")

    def test_clamp_timeout(self):
        assert clamp_timeout(None, "scaffold", None) == 60
        assert clamp_timeout(999_999, "scaffold", None) == 1_800
        assert clamp_timeout(500, "freehand", 30) == 30
        assert clamp_timeout("bad", "freehand", None) == 120


class TestMemory:
    def test_set_delete(self):
        n, msg = apply_memory_op({}, {"op": "set", "key": "a", "text": "1"})
        assert n == {"a": "1"} and "saved" in msg
        n, msg = apply_memory_op(n, {"op": "delete", "key": "a"})
        assert n == {} and "deleted" in msg

    def test_full_and_errors(self):
        full = {str(i): "x" for i in range(MAX_MEMORY_NOTES)}
        n, msg = apply_memory_op(full, {"op": "set", "key": "new", "text": "y"})
        assert n is full and "full" in msg
        assert "error" in apply_memory_op({}, {"op": "set"})[1]
        assert "error" in apply_memory_op({}, {"op": "nope", "key": "k"})[1]


def test_truncate_middle():
    t = truncate_middle("a" * 100 + "b" * 100, limit=100)
    assert t.startswith("a") and t.endswith("b") and "truncated" in t and len(t) < 200


def test_render_messages_native_vs_flat():
    hist = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "name": "shell", "args": {"command": "ls"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "shell", "content": "exit 0"},
    ]
    native = render_messages("lmstudio", "sys", hist)
    assert native[2]["tool_calls"][0]["function"]["arguments"] == '{"command": "ls"}'
    assert native[3] == {"role": "tool", "tool_call_id": "c1", "content": "exit 0"}
    flat = render_messages("gemini", "sys", hist)
    assert "[tool calls] shell" in flat[2]["content"] and flat[3]["role"] == "user"
    # Ollama's /api/chat takes the arguments as an object and names the tool
    ollama = render_messages("ollama", "sys", hist)
    assert ollama[2]["tool_calls"][0]["function"]["arguments"] == {"command": "ls"}
    assert ollama[3]["role"] == "tool" and ollama[3]["tool_name"] == "shell"


def test_ollama_round_trips_tool_calls(monkeypatch):
    import httpx

    from triforce.llm.providers.ollama import OllamaProvider

    sent = {}

    class R:
        is_error = False

        def json(self):
            return {"message": {"content": "", "tool_calls": [
                        {"function": {"name": "shell", "arguments": {"command": "ls"}}},
                        {"function": {"name": "memory", "arguments": '{"op": "set"}'}}]},
                    "prompt_eval_count": 120, "eval_count": 8, "done_reason": "stop"}

    def post(url, json, timeout):
        sent.update(url=url, body=json, timeout=timeout)
        return R()

    monkeypatch.setattr(httpx, "post", post)
    resp = OllamaProvider(host="http://ollama.test").generate(
        "m", [{"role": "user", "content": "hi"}], [{"type": "function", "function": {}}],
        {"max_tokens": 4096, "timeout_seconds": 300, "num_ctx": 32000})
    assert sent["url"].endswith("/api/chat") and sent["timeout"] == 300
    assert sent["body"]["options"]["num_predict"] == 4096 and sent["body"]["tools"]
    # a fixed window, and an oversized prompt fails instead of losing its oldest turns
    assert sent["body"]["options"]["num_ctx"] == 32000
    assert sent["body"]["truncate"] is False and sent["body"]["shift"] is False
    assert [c["args"] for c in resp.function_calls] == [{"command": "ls"}, {"op": "set"}]
    assert resp.usage == {"input": 120, "output": 8, "cached": 0}


def test_ollama_error_keeps_ollamas_message(monkeypatch):
    import httpx

    from triforce.llm.providers.ollama import OllamaProvider

    req = httpx.Request("POST", "http://ollama.test/api/chat")
    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: httpx.Response(
        400, json={"error": "input length exceeds the context length"}, request=req))
    with pytest.raises(httpx.HTTPStatusError) as e:
        OllamaProvider(host="http://ollama.test").generate("m", [], None, {"num_ctx": 4096})
    assert "exceeds the context length" in str(e.value)
    assert e.value.response.status_code == 400  # still non-retryable in dh_llm_turn


@pytest.mark.asyncio
async def test_llm_turn_sends_the_window_the_meter_reports(monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand import activities as a
    from triforce.llm.providers import registry as providers
    from triforce.llm.providers.base import ProviderResponse
    from triforce.llm.registry import get_registry

    seen = {}

    class Fake:
        def generate(self, base_id, messages, tools, params):
            seen.update(params)
            return ProviderResponse(text="ok")

    monkeypatch.setattr(providers, "get_provider", lambda name: Fake())
    await ActivityEnvironment().run(a.dh_llm_turn, a.LLMTurnRequest("gemma-4-12b", []))
    assert seen["num_ctx"] == get_registry().get("gemma-4-12b").context_window


def test_ollama_models_can_drive_the_loop():
    from triforce.durablehand.activities import SUPPORTED_PROVIDERS

    assert {"lmstudio", "ollama"} <= SUPPORTED_PROVIDERS and "gemini" not in SUPPORTED_PROVIDERS


class TestGeminiErrors:
    class E(Exception):
        def __init__(self, code):
            super().__init__(f"http {code}")
            self.code = code

    def test_4xx_non_retryable(self):
        from temporalio.exceptions import ApplicationError

        err = classify_gemini_error(self.E(400))
        assert isinstance(err, ApplicationError) and err.non_retryable

    @pytest.mark.parametrize("code", [408, 429, 500, 503])
    def test_retryable_passthrough(self, code):
        e = self.E(code)
        assert classify_gemini_error(e) is e


# ---------------------------------------------------------------------------
# Workflow with mocked activities
# ---------------------------------------------------------------------------

temporalio = pytest.importorskip("temporalio")
from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowFailureError  # noqa: E402,F401
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from triforce.durablehand.activities import (  # noqa: E402
    ApprovalCheck,
    GateDecision,
    LLMTurnRequest,
    LLMTurnResult,
    ModelInfo,
    ShellRequest,
    ShellResult,
)
from triforce.durablehand.core import Budget as _Budget  # noqa: E402
from triforce.durablehand.workflow import DurableHandInput, DurableHandWorkflow  # noqa: E402

SCRIPT: list = []
RAN: list = []
BOUNDARIES: list = []  # boundary named by each assess/run request


@activity.defn(name="dh_resolve_model")
async def fake_resolve(model_id: str) -> ModelInfo:
    provider = "gemini" if model_id == "cloud" else "lmstudio"
    return ModelInfo(model_id, provider, ["tier:local", "role:fast"],
                     1.0 if model_id == "paid" else 0.0, 8000, provider == "lmstudio",
                     sandbox_network="none" if model_id == "boxed" else None)


STOPPED: list = []
HANGING: list = []  # set once a fake activity is blocked
STOP_HANGS: list = []  # non-empty: removal blocks
STOP_FAILS: list = []  # non-empty: removal cannot be confirmed


@activity.defn(name="dh_sandbox_stop")
async def fake_stop(_: str = "") -> None:
    if STOP_HANGS:
        HANGING.append(1)
        await asyncio.sleep(STOP_HANGS[0])
    STOPPED.append(1)
    if STOP_FAILS:
        from temporalio.exceptions import ApplicationError

        raise ApplicationError("the sandbox container is still present")


@activity.defn(name="dh_llm_turn")
async def fake_llm(req: LLMTurnRequest) -> LLMTurnResult:
    return SCRIPT.pop(0)


@activity.defn(name="dh_assess_shell")
async def fake_assess(req: ShellRequest) -> GateDecision:
    BOUNDARIES.append(req.boundary)
    if "rm" in req.command:
        return GateDecision("deny", "destructive", True)
    if "deploy" in req.command:
        return GateDecision("escalate", "needs approval")
    if "write" in req.command:  # sandbox-style: allowed, but not read-only
        return GateDecision("allow", "runs in the container sandbox")
    return GateDecision("allow", "ok", read_only=True)


@activity.defn(name="dh_verify_approval")
async def fake_verify(req: ApprovalCheck) -> bool:
    return req.proof == "good-proof"


@activity.defn(name="dh_run_shell")
async def fake_shell(req: ShellRequest) -> ShellResult:
    BOUNDARIES.append(req.boundary)
    if "hang" in req.command:
        HANGING.append(1)
        await asyncio.sleep(60)
    if "crash" in req.command:
        raise RuntimeError("worker lost")
    RAN.append(req.command)
    return ShellResult(f"ran {req.command}", 0)


def call(cid, name, **args):
    return {"id": cid, "name": name, "args": args}


@pytest.fixture
async def env():
    try:
        e = await WorkflowEnvironment.start_time_skipping()
    except Exception as exc:  # pragma: no cover — no test server available offline
        pytest.skip(f"Temporal test server unavailable: {exc}")
    yield e
    await e.shutdown()


def _worker(env, q):
    return Worker(env.client, task_queue=q, workflows=[DurableHandWorkflow],
                  activities=[fake_resolve, fake_llm, fake_assess, fake_shell, fake_verify,
                              fake_stop])


async def run_wf(env, inp):
    q = f"dh-{uuid.uuid4()}"
    async with _worker(env, q):
        return await env.client.execute_workflow(
            DurableHandWorkflow.run, inp, id=f"wf-{uuid.uuid4()}", task_queue=q)


async def test_workflow_gate_memory_and_meter(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "memory", op="set", key="plan", text="list then answer"),
                           call("c2", "shell", command="ls"),
                           call("c3", "shell", command="rm -rf /")],
                      {"input": 100, "output": 10}, "lmstudio"),
        LLMTurnResult("all done", [], {"input": 200, "output": 5}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="paid"))
    assert res.status == "done" and res.answer == "all done"
    assert RAN == ["ls"]  # rm was refused by the gate
    assert res.notes == {"plan": "list then answer"}
    assert res.turns == 2 and res.usd == pytest.approx(0.315)
    assert res.meter_line.startswith("[harness] turn 2")


async def test_workflow_turn_budget(env):
    SCRIPT[:] = [LLMTurnResult("", [call("c1", "shell", command="ls")], {}, "lmstudio")] * 5
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="m",
                                             budget=_Budget(max_turns=2)))
    assert res.status == "budget" and res.turns == 2


async def test_unmetered_paid_model_stops(env):
    SCRIPT[:] = [LLMTurnResult("", [call("c1", "shell", command="ls")], {}, "lmstudio")] * 3
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="paid",
                                             budget=_Budget(max_turns=9, max_usd=1.0)))
    assert res.status == "budget" and "cannot be enforced" in res.answer and RAN == []


async def test_unsupported_provider_refused(env):
    res = await run_wf(env, DurableHandInput(task="t", model_id="cloud"))
    assert res.status == "error" and "round-trip" in res.answer


async def test_shell_crash_reports_unknown_outcome_and_never_reruns(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("checked", [], {}, "lmstudio"),
    ]
    RAN.clear()
    q = f"dh-{uuid.uuid4()}"
    async with _worker(env, q):
        h = await env.client.start_workflow(DurableHandWorkflow.run,
                                            DurableHandInput(task="t", model_id="m"),
                                            id=f"wf-{uuid.uuid4()}", task_queue=q)
        res = await h.result()
        hist = [e async for e in h.fetch_history_events()]
    # The model answered without inspecting anything: success must not be reported.
    assert res.status == "unknown_outcome"
    scheduled = [e for e in hist if e.HasField("activity_task_scheduled_event_attributes")
                 and e.activity_task_scheduled_event_attributes.activity_type.name == "dh_run_shell"]
    assert len(scheduled) == 1


async def test_escalation_times_out_without_approval(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "shell", command="deploy prod")], {}, "lmstudio"),
        LLMTurnResult("gave up", [], {}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="m"))
    assert res.status == "done" and RAN == []


async def test_escalation_approved_by_signal(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "shell", command="deploy prod")], {}, "lmstudio"),
        LLMTurnResult("deployed", [], {}, "lmstudio"),
    ]
    RAN.clear()
    q = f"dh-{uuid.uuid4()}"
    async with _worker(env, q):
        h = await env.client.start_workflow(DurableHandWorkflow.run,
                                            DurableHandInput(task="t", model_id="m"),
                                            id=f"wf-{uuid.uuid4()}", task_queue=q)
        pending = None
        for _ in range(50):
            pending = await h.query(DurableHandWorkflow.pending_approval)
            if pending:
                break
        assert pending and pending["command"] == "deploy prod"
        await h.signal(DurableHandWorkflow.approve, args=["wrong-id", True])  # ignored
        await h.signal(DurableHandWorkflow.approve, args=[pending["call_id"], True, "good-proof"])
        res = await h.result()
    assert res.answer == "deployed" and RAN == ["deploy prod"]


async def test_unknown_outcome_blocks_rest_of_turn(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("x", "shell", command="crash now"),
                           call("x", "shell", command="ls")], {}, "lmstudio"),
        LLMTurnResult("inspected", [], {}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="m"))
    assert res.status == "unknown_outcome" and RAN == []  # ls did not run behind the barrier


async def test_inspection_clears_the_recovery_barrier(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("", [call("b", "shell", command="ls")], {}, "lmstudio"),
        LLMTurnResult("verified", [], {}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="m"))
    assert res.status == "done" and RAN == ["ls"]


async def test_sandbox_crash_removes_the_container(env):
    """A command started by `docker exec` outlives a lost worker, so an unknown
    outcome must not leave it running next to the next command."""
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("", [call("b", "shell", command="ls")], {}, "lmstudio"),
        LLMTurnResult("verified", [], {}, "lmstudio"),
    ]
    RAN.clear()
    STOPPED.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="boxed"))
    assert res.status == "done" and RAN == ["ls"]
    assert len(STOPPED) == 2  # once after the unknown outcome, once at the end
    STOPPED.clear()
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("checked", [], {}, "lmstudio"),
    ]
    await run_wf(env, DurableHandInput(task="t", model_id="m"))
    assert STOPPED == []  # host mode has no container to remove


async def test_sandbox_write_is_refused_behind_the_recovery_barrier(env):
    """The sandbox gate allows everything, but after an unknown outcome only a
    command it reports as read-only runs: a write could repeat a half-done change."""
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("", [call("b", "shell", command="write out.txt")], {}, "lmstudio"),
        LLMTurnResult("looks fine", [], {}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="boxed"))
    assert res.status == "unknown_outcome" and RAN == []


async def test_sandbox_blocks_commands_until_removal_is_confirmed(env):
    """If the container cannot be removed, the old command may still be changing
    files in it: nothing runs, not even an inspection, until it is gone."""
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="crash now")], {}, "lmstudio"),
        LLMTurnResult("", [call("b", "shell", command="ls")], {}, "lmstudio"),
        LLMTurnResult("gave up", [], {}, "lmstudio"),
    ]
    RAN.clear()
    STOPPED.clear()
    STOP_FAILS.append(1)
    try:
        res = await run_wf(env, DurableHandInput(task="t", model_id="boxed"))
    finally:
        STOP_FAILS.clear()
    assert res.status == "unknown_outcome" and RAN == []
    assert len(STOPPED) >= 3  # retried before the next command, never assumed done


def test_durablehand_is_off_by_default_and_local_only():
    from triforce.temporal.worker import durablehand_allowed as ok

    assert not ok({}, "localhost:7233")
    assert ok({"DURABLEHAND_ENABLED": "1"}, "localhost:7233")
    assert ok({"DURABLEHAND_ENABLED": "1"}, "127.0.0.1:7233")
    assert not ok({"DURABLEHAND_ENABLED": "1"}, "temporal.prod.example:7233")
    assert ok({"DURABLEHAND_ENABLED": "1", "DURABLEHAND_ALLOW_REMOTE": "1"},
              "temporal.prod.example:7233")


async def test_bounded_reader_keeps_head_and_tail_only():
    import asyncio

    from triforce.durablehand.activities import _read_bounded

    r = asyncio.StreamReader()
    r.feed_data(b"A" * 500_000 + b"Z" * 500_000)
    r.feed_eof()
    text = await _read_bounded(r, 1000)
    assert text.startswith("A") and text.endswith("Z") and "truncated" in text
    assert len(text) < 1200


def test_containment_available_on_this_platform():
    from triforce.durablehand.activities import ensure_containment

    assert ensure_containment() is True


async def test_approval_is_single_use_even_with_reused_call_ids(env):
    # The provider reuses the same call id for two different escalated commands.
    SCRIPT[:] = [
        LLMTurnResult("", [call("same", "shell", command="deploy one")], {}, "lmstudio"),
        LLMTurnResult("", [call("same", "shell", command="deploy two")], {}, "lmstudio"),
        LLMTurnResult("end", [], {}, "lmstudio"),
    ]
    RAN.clear()
    q = f"dh-{uuid.uuid4()}"
    async with _worker(env, q):
        h = await env.client.start_workflow(
            DurableHandWorkflow.run,
            DurableHandInput(task="t", model_id="m", approval_timeout_minutes=1),
            id=f"wf-{uuid.uuid4()}", task_queue=q)
        first = None
        for _ in range(50):
            first = await h.query(DurableHandWorkflow.pending_approval)
            if first:
                break
        assert first["command"] == "deploy one"
        await h.signal(DurableHandWorkflow.approve, args=[first["call_id"], True, "good-proof"])
        res = await h.result()  # second escalation times out: old approval is not reused
    assert RAN == ["deploy one"] and res.answer == "end"


async def test_real_shell_activity_fails_closed_on_missing_workdir():
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand.activities import dh_assess_shell, dh_run_shell

    req = ShellRequest("git status", "Z:/definitely/not/here", 5, boundary="host")
    gate = await ActivityEnvironment().run(dh_assess_shell, req)
    assert gate.verdict == "deny"
    res = await ActivityEnvironment().run(dh_run_shell, req)
    assert res.exit_code == -2 and "not run" in res.output


async def test_real_shell_activity_runs_and_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(tmp_path))
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand.activities import dh_run_shell

    ok = await ActivityEnvironment().run(dh_run_shell, ShellRequest("echo hola", str(tmp_path), 30, boundary="host"))
    assert ok.exit_code == 0 and "hola" in ok.output
    slow = await ActivityEnvironment().run(
        dh_run_shell, ShellRequest("Start-Sleep 30" if __import__("platform").system() == "Windows"
                                   else "sleep 30", str(tmp_path), 2, boundary="host"))
    assert slow.timed_out and slow.exit_code == -1


def test_desktop_bypass_denied():
    from triforce.decision import Verdict, assess_shell_command

    r = assess_shell_command("agent-desktop click --headed @x:e1", model=object())
    assert r.verdict is Verdict.DENY


async def test_workdir_must_be_under_a_configured_root(tmp_path, monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand.activities import dh_assess_shell, dh_run_shell

    allowed = tmp_path / "ok"
    allowed.mkdir()
    monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(allowed))
    req = ShellRequest("echo hola", str(tmp_path), 10, boundary="host")  # parent of the root: outside
    assert (await ActivityEnvironment().run(dh_assess_shell, req)).verdict == "deny"
    assert (await ActivityEnvironment().run(dh_run_shell, req)).exit_code == -2


async def test_approval_needs_a_valid_proof(monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand.activities import ApprovalCheck, dh_verify_approval
    from triforce.durablehand.core import approval_proof

    run = ActivityEnvironment().run
    good = approval_proof("s" * 32, "n1", "rm x", "/w")
    monkeypatch.delenv("DURABLEHAND_APPROVAL_SECRET", raising=False)
    assert not await run(dh_verify_approval, ApprovalCheck("n1", "rm x", "/w", good))  # no secret
    monkeypatch.setenv("DURABLEHAND_APPROVAL_SECRET", "s" * 32)
    assert await run(dh_verify_approval, ApprovalCheck("n1", "rm x", "/w", good))
    assert not await run(dh_verify_approval, ApprovalCheck("n1", "rm y", "/w", good))  # other cmd
    assert not await run(dh_verify_approval, ApprovalCheck("n2", "rm x", "/w", good))  # other nonce
    assert not await run(dh_verify_approval, ApprovalCheck("n1", "rm x", "/w", ""))


async def test_unauthenticated_approval_does_not_run(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("a", "shell", command="deploy prod")], {}, "lmstudio"),
        LLMTurnResult("ok", [], {}, "lmstudio"),
    ]
    RAN.clear()
    q = "dh-" + uuid.uuid4().hex
    async with _worker(env, q):
        h = await env.client.start_workflow(
            DurableHandWorkflow.run, DurableHandInput(task="t", model_id="m"),
            id="wf-" + uuid.uuid4().hex, task_queue=q)
        pending = None
        for _ in range(100):
            pending = await h.query(DurableHandWorkflow.pending_approval)
            if pending:
                break
        await h.signal(DurableHandWorkflow.approve, args=[pending["call_id"], True, "forged"])
        await h.result()
    assert RAN == []


# ---------------------------------------------------------------------------
# Container sandbox (DURABLEHAND_SANDBOX=docker)
# ---------------------------------------------------------------------------

def _docker_ok(image: str = "bash:3.2") -> bool:
    import shutil
    import subprocess

    if not shutil.which("docker"):
        return False
    r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    return r.returncode == 0


class TestSandbox:
    def test_off_by_default(self, monkeypatch):
        from triforce.durablehand import activities as a

        monkeypatch.delenv("DURABLEHAND_SANDBOX", raising=False)
        assert not a.sandbox_enabled()

    def test_argv_is_locked_down(self, monkeypatch, tmp_path):
        from triforce.durablehand import activities as a

        monkeypatch.delenv("DURABLEHAND_SANDBOX_NETWORK", raising=False)
        monkeypatch.delenv("DURABLEHAND_SANDBOX_USER", raising=False)
        monkeypatch.setattr(a, "sandbox_user", lambda: "1234:1234")  # also on a root runner
        argv = a.sandbox_start_argv(str(tmp_path), "n1")
        assert argv[:4] == ["docker", "run", "--detach", "--rm"]
        assert argv[argv.index("--network") + 1] == "none"
        assert "ALL" in argv and "no-new-privileges" in argv
        assert argv[-2] == "sleep" and int(argv[-1]) >= 60       # dies on its own
        mounts = [x for x in argv if x.startswith("type=bind")]
        assert len(mounts) == 1 and mounts[0].endswith("target=/workspace")
        # never root where the host has real uids: no setuid-root file can be left
        # in the mounted folder, and the user's own folder stays writable
        monkeypatch.setattr(a, "sandbox_user", lambda: "1234:1234")
        as_user = a.sandbox_start_argv(str(tmp_path), "n1")
        assert as_user[as_user.index("--user") + 1] == "1234:1234"
        assert as_user.index("--user") < as_user.index(a.sandbox_image())
        monkeypatch.setattr(a, "sandbox_user", lambda: None)
        assert "--user" not in a.sandbox_start_argv(str(tmp_path), "n1")
        if hasattr(os, "getuid"):
            monkeypatch.undo()
            monkeypatch.delenv("DURABLEHAND_SANDBOX_USER", raising=False)
            assert a.sandbox_user() == f"{os.getuid()}:{os.getgid()}"
        # a root worker must not hand the container root either
        monkeypatch.setattr(a, "sandbox_user", lambda: "0:0")
        assert "root" in a.sandbox_user_problem()
        with pytest.raises(ValueError):
            a.sandbox_start_argv(str(tmp_path), "n1")
        for bad in ("0:1000", "1000:0", "nobody", "1000", "1000:1000,x"):
            monkeypatch.setattr(a, "sandbox_user", lambda bad=bad: bad)
            assert a.sandbox_user_problem()
        monkeypatch.setattr(a, "sandbox_user", lambda: None)
        ex = a.sandbox_exec_argv("echo hi; rm -rf /", "n1")
        # git's repository-configured helpers stay off inside the container too
        assert "GIT_CONFIG_KEY_0=core.fsmonitor" in ex and "GIT_CONFIG_VALUE_0=false" in ex
        assert "GIT_CONFIG_VALUE_2=/dev/null" in ex
        assert ex[-3:] == ["sh", "-c", "echo hi; rm -rf /"]      # one argument, no host shell
        assert a.sandbox_name("w", "r1") != a.sandbox_name("w", "r2")

    @pytest.mark.asyncio
    async def test_mount_option_smuggling_refused(self, monkeypatch, tmp_path):
        from temporalio.testing import ActivityEnvironment
        from triforce.durablehand import activities as a

        bad = tmp_path / "x,readonly=false"
        bad.mkdir()
        monkeypatch.setenv("DURABLEHAND_SANDBOX", "docker")
        monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(tmp_path))
        with pytest.raises(ValueError):
            a.sandbox_start_argv(str(bad), "n1")
        d = await ActivityEnvironment().run(a.dh_assess_shell, a.ShellRequest("ls", str(bad), 5, boundary="docker:none"))
        assert d.verdict == "deny"
        r = await ActivityEnvironment().run(a.dh_run_shell, a.ShellRequest("ls", str(bad), 5, boundary="docker:none"))
        assert r.exit_code == -2

    def test_prompt_describes_the_container(self):
        p = build_system_prompt("freehand", {}, "sh, Linux", "/workspace", "none")
        assert "container" in p and "no network" in p and "approval" in p
        assert "PLAN" in build_system_prompt("scaffold", {}, "sh, Linux", "/workspace", "bridge")

    @pytest.mark.asyncio
    async def test_gate_allows_everything_in_sandbox(self, monkeypatch, tmp_path):
        from temporalio.testing import ActivityEnvironment
        from triforce.durablehand import activities as a

        monkeypatch.setenv("DURABLEHAND_SANDBOX", "docker")
        monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(tmp_path))
        monkeypatch.setattr(a, "sandbox_user", lambda: "0:0")  # a root worker is refused
        d = await ActivityEnvironment().run(
            a.dh_assess_shell, a.ShellRequest("ls", str(tmp_path), 5, boundary="docker:none"))
        assert d.verdict == "deny" and "root" in d.reason
        monkeypatch.setattr(a, "sandbox_user", lambda: "1234:1234")
        d = await ActivityEnvironment().run(
            a.dh_assess_shell, a.ShellRequest("rm -rf / | cat", str(tmp_path), 5, boundary="docker:none"))
        assert d.verdict == "allow" and not d.read_only
        (tmp_path / "a.txt").write_text("x", encoding="utf-8")
        d = await ActivityEnvironment().run(
            a.dh_assess_shell, a.ShellRequest("cat a.txt", str(tmp_path), 5, boundary="docker:none"))
        assert d.verdict == "allow" and d.read_only
        # the workdir root rule still applies
        d = await ActivityEnvironment().run(
            a.dh_assess_shell, a.ShellRequest("ls", str(tmp_path.parent), 5, boundary="docker:none"))
        assert d.verdict == "deny"

    @pytest.mark.skipif(not _docker_ok(), reason="docker or the bash:3.2 image is missing")
    @pytest.mark.asyncio
    async def test_real_container(self, monkeypatch, tmp_path):
        from temporalio.testing import ActivityEnvironment
        from triforce.durablehand import activities as a

        monkeypatch.setenv("DURABLEHAND_SANDBOX", "docker")
        monkeypatch.setenv("DURABLEHAND_SANDBOX_IMAGE", "bash:3.2")
        monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(tmp_path))
        monkeypatch.setenv("SECRET_ON_HOST", "leak-me")
        if hasattr(os, "getuid") and os.getuid() == 0:  # a root runner names a user
            monkeypatch.setenv("DURABLEHAND_SANDBOX_USER", "65534:65534")
            os.chown(tmp_path, 65534, 65534)
        (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
        run = lambda c, t=60: ActivityEnvironment().run(  # noqa: E731
            a.dh_run_shell, a.ShellRequest(c, str(tmp_path), t, boundary="docker:none"))

        r = await run("cat a.txt | wc -l && echo made > b.txt && pwd")
        assert r.exit_code == 0 and "/workspace" in r.output
        assert (tmp_path / "b.txt").read_text().strip() == "made"   # workdir persists
        r = await run("echo [$SECRET_ON_HOST]; ls /c /mnt/c /Users 2>&1; id -u")
        assert "leak-me" not in r.output and r.output.count("No such file") == 3
        if a.sandbox_user():  # POSIX host: the worker's uid, never root
            uid = a.sandbox_user().split(":")[0]
            assert r.output.strip().splitlines()[-1] == uid != "0"
            st = os.stat(tmp_path / "b.txt")
            assert str(st.st_uid) == uid and not st.st_mode & 0o4000
        r = await run("wget -q -T 3 -O - http://example.com; echo rc=$?")
        assert "rc=0" not in r.output                               # no network
        try:
            # state outside the folder lasts for the task; `cd` does not carry over
            await run("echo kept > /tmp/state && cd /tmp")
            r = await run("cat /tmp/state && pwd")
            assert "kept" in r.output and "/workspace" in r.output
            r = await run("sleep 60", 3)
            assert r.timed_out and r.exit_code == -1 and "reset" in r.output
            r = await run("cat /tmp/state 2>&1; echo alive")       # fresh container
            assert "kept" not in r.output and "alive" in r.output
            # a running container with another network is replaced, not reused
            name = a.sandbox_name(*(getattr(ActivityEnvironment().info, k)
                                    for k in ("workflow_id", "workflow_run_id")))
            await a._docker("rm", "-f", name)
            code, _ = await a._docker("run", "-d", "--rm", "--name", name, "--network",
                                      "bridge", "bash:3.2", "sleep", "60")
            assert code == 0
            r = await run("echo alive")
            assert r.exit_code == 0 and "alive" in r.output
            _, net = await a._docker("inspect", "-f", "{{.HostConfig.NetworkMode}}", name)
            assert net == "none"
        finally:
            await ActivityEnvironment().run(a.dh_sandbox_stop, "")
        import subprocess
        left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=durablehand-"],
                              capture_output=True, text=True).stdout.strip()
        assert left == ""


# ---------------------------------------------------------------------------
# Progress query and the sandbox requirement (used by the UI chat)
# ---------------------------------------------------------------------------


async def test_progress_query_lists_each_step(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "memory", op="set", key="plan", text="x"),
                           call("c2", "shell", command="ls"),
                           call("c3", "shell", command="rm -rf /")], {}, "lmstudio"),
        LLMTurnResult("done", [], {}, "lmstudio"),
    ]
    RAN.clear()
    q = f"dh-{uuid.uuid4()}"
    async with _worker(env, q):
        h = await env.client.start_workflow(DurableHandWorkflow.run,
                                            DurableHandInput(task="t", model_id="m"),
                                            id=f"wf-{uuid.uuid4()}", task_queue=q)
        await h.result()
        snap = await h.query(DurableHandWorkflow.progress)
    assert snap["total"] == 4
    assert snap["lines"] == [
        "note set plan",
        "running: ls",
        "$ ls -> exit 0",
        "$ rm -rf / -> refused by safety gate: destructive",
    ]


async def test_require_sandbox_refuses_a_host_worker(env):
    SCRIPT[:] = [LLMTurnResult("", [call("c1", "shell", command="ls")], {}, "lmstudio")]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="m", require_sandbox=True))
    assert res.status == "error" and "requires the container sandbox" in res.answer
    assert RAN == [] and len(SCRIPT) == 1  # no model call, no command


async def test_require_sandbox_runs_on_a_sandboxed_worker(env):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "shell", command="ls")], {}, "lmstudio"),
        LLMTurnResult("ok", [], {}, "lmstudio"),
    ]
    RAN.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id="boxed", require_sandbox=True))
    assert res.status == "done" and RAN == ["ls"]


# ---------------------------------------------------------------------------
# Every command is bound to the boundary its task started with
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("expected,sandbox,network", [
    ("docker:none", "", ""),            # sandboxed task, worker without the sandbox
    ("host", "docker", ""),             # host task, sandboxed worker
    ("docker:none", "docker", "bridge"),  # the worker would add a network
    ("", "", ""),                       # request that names no boundary
    ("", "docker", ""),
])
async def test_shell_refuses_a_worker_with_another_boundary(
        monkeypatch, tmp_path, expected, sandbox, network):
    from temporalio.testing import ActivityEnvironment

    from triforce.durablehand import activities as a

    monkeypatch.setenv("DURABLEHAND_WORKDIRS", str(tmp_path))
    monkeypatch.setenv("DURABLEHAND_SANDBOX", sandbox)
    monkeypatch.setenv("DURABLEHAND_SANDBOX_NETWORK", network)

    async def no_process(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(a.asyncio, "create_subprocess_exec", no_process)
    req = ShellRequest("echo hola", str(tmp_path), 5, boundary=expected)
    gate = await ActivityEnvironment().run(a.dh_assess_shell, req)
    assert gate.verdict == "deny" and "boundary" in gate.reason and not gate.read_only
    res = await ActivityEnvironment().run(a.dh_run_shell, req)
    assert res.exit_code == -2 and "not run" in res.output and "boundary" in res.output


@pytest.mark.parametrize("model_id,expected", [("boxed", "docker:none"), ("m", "host")])
async def test_workflow_sends_the_boundary_with_every_command(env, model_id, expected):
    SCRIPT[:] = [
        LLMTurnResult("", [call("c1", "shell", command="ls"),
                           call("c2", "shell", command="write x")], {}, "lmstudio"),
        LLMTurnResult("ok", [], {}, "lmstudio"),
    ]
    BOUNDARIES.clear()
    res = await run_wf(env, DurableHandInput(task="t", model_id=model_id))
    assert res.status == "done"
    assert BOUNDARIES == [expected] * 4  # assessed and run, twice


@pytest.mark.parametrize("command,stuck_removal", [("hang", False), ("ls", True)])
async def test_cancel_during_a_command_ends_the_task(env, monkeypatch, command, stuck_removal):
    """Cancelling must not look like a command with an unknown outcome: the model
    would get another turn and keep working after the user stopped it."""
    from temporalio.client import WorkflowFailureError
    from temporalio.exceptions import CancelledError

    SCRIPT[:] = [
        LLMTurnResult("", [call("c0", "shell", command="crash")], {}, "lmstudio"),
    ] if stuck_removal else []
    SCRIPT.extend([
        LLMTurnResult("", [call("c1", "shell", command=command)], {}, "lmstudio"),
        LLMTurnResult("kept going", [], {}, "lmstudio"),
    ])
    turns_left = 2 if stuck_removal else 1
    HANGING.clear()
    STOPPED.clear()
    STOP_HANGS[:] = [60] if stuck_removal else []
    q = f"dh-{uuid.uuid4()}"
    try:
        async with _worker(env, q):
            handle = await env.client.start_workflow(
                DurableHandWorkflow.run, DurableHandInput(task="t", model_id="boxed"),
                id=f"wf-{uuid.uuid4()}", task_queue=q)
            for _ in range(400):
                if HANGING:
                    break
                await asyncio.sleep(0.05)
            assert HANGING
            STOP_HANGS.clear()
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as err:
                await asyncio.wait_for(handle.result(), 20)
    finally:
        STOP_HANGS.clear()
    assert isinstance(err.value.cause, CancelledError)
    assert len(SCRIPT) == turns_left  # the model got no further turn
    assert STOPPED  # and the container was still removed


async def test_cancel_during_the_final_removal_does_not_cancel_it(env):
    SCRIPT[:] = [LLMTurnResult("all done", [], {}, "lmstudio")]
    HANGING.clear()
    STOPPED.clear()
    STOP_HANGS[:] = [0.5]
    q = f"dh-{uuid.uuid4()}"
    try:
        async with _worker(env, q):
            handle = await env.client.start_workflow(
                DurableHandWorkflow.run, DurableHandInput(task="t", model_id="boxed"),
                id=f"wf-{uuid.uuid4()}", task_queue=q)
            for _ in range(400):
                if HANGING:
                    break
                await asyncio.sleep(0.05)
            assert HANGING
            await handle.cancel()
            res = await asyncio.wait_for(handle.result(), 20)
            history = [e async for e in handle.fetch_history_events()]
    finally:
        STOP_HANGS.clear()
    assert res.status == "done" and STOPPED == [1]
    assert not any(e.HasField("activity_task_cancel_requested_event_attributes") for e in history)


async def test_removal_queued_behind_a_command_has_a_deadline(env):
    """The cancelled command keeps the only worker slot, so the removal stays queued."""
    SCRIPT[:] = [LLMTurnResult("", [call("c1", "shell", command="hang")], {}, "lmstudio")]
    HANGING.clear()
    STOPPED.clear()
    q = f"dh-{uuid.uuid4()}"
    async with Worker(env.client, task_queue=q, workflows=[DurableHandWorkflow],
                      activities=[fake_resolve, fake_llm, fake_assess, fake_shell, fake_stop],
                      max_concurrent_activities=1):
        handle = await env.client.start_workflow(
            DurableHandWorkflow.run, DurableHandInput(task="t", model_id="boxed"),
            id=f"wf-{uuid.uuid4()}", task_queue=q)
        for _ in range(400):
            if HANGING:
                break
            await asyncio.sleep(0.05)
        assert HANGING
        await handle.cancel()
        removal = None
        for _ in range(200):
            events = [e async for e in handle.fetch_history_events()]
            removal = next((e for e in events if e.activity_task_scheduled_event_attributes
                            .activity_type.name == "dh_sandbox_stop"), None)
            if removal:
                break
            await asyncio.sleep(0.05)
        assert removal and STOPPED == []  # queued behind the command, not running
        limit = removal.activity_task_scheduled_event_attributes.schedule_to_close_timeout
        # Without a limit the server records 0 or the run's own (unlimited) timeout.
        assert limit.ToTimedelta() == timedelta(minutes=10)
        await handle.terminate()
