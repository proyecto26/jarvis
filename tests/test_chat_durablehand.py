"""The UI chat responder that hands messages to DurableHand (no Temporal needed)."""

import asyncio

import pytest

from tests.integration import importorskip
from triforce.server.durablehand import (
    ChatTaskConfig,
    DurableHandResponder,
    build_task,
    chat_backend_is_durablehand,
)

importorskip("temporalio")


class FakeHandle:
    id = "chat-test"

    def __init__(self, snapshots, result, hang=False):
        self._snapshots = list(snapshots)
        self._result = result
        self._hang = hang
        self.cancelled = False

    async def result(self):
        if self._hang:
            await asyncio.Event().wait()
        while len(self._snapshots) > 1:
            await asyncio.sleep(0.01)
        return self._result

    async def query(self, name, rpc_timeout=None):
        assert name == "progress"
        if len(self._snapshots) > 1:
            return self._snapshots.pop(0)
        return self._snapshots[0]

    async def cancel(self):
        self.cancelled = True


class FakeClient:
    def __init__(self, handle):
        self.handle = handle
        self.started = []
        self.looked_up = []

    def get_workflow_handle(self, workflow_id):
        self.looked_up.append(workflow_id)
        return self.handle

    async def start_workflow(self, workflow, inp, **kwargs):
        self.started.append((workflow, inp, kwargs))
        return self.handle


def _config(tmp_path, **extra):
    env = {"DANTE_CHAT_MODEL": "m", "DANTE_CHAT_WORKDIR": str(tmp_path), **extra}
    return ChatTaskConfig(env)


def _responder(tmp_path, handle):
    client = FakeClient(handle)

    async def factory():
        return client

    return DurableHandResponder(_config(tmp_path), factory, poll_s=0.005), client


async def _collect(responder, text, cancel=None):
    cancel = cancel or asyncio.Event()
    return [c async for c in responder.stream(text, cancel)]


def test_backend_switch():
    assert chat_backend_is_durablehand({"DANTE_CHAT_BACKEND": " DurableHand "})
    assert not chat_backend_is_durablehand({})


def test_config_problems(tmp_path):
    assert "DANTE_CHAT_MODEL" in ChatTaskConfig({}).problem()
    assert "DANTE_CHAT_WORKDIR" in ChatTaskConfig({"DANTE_CHAT_MODEL": "m"}).problem()
    bad = ChatTaskConfig({"DANTE_CHAT_MODEL": "m", "DANTE_CHAT_WORKDIR": "relative/dir"})
    assert "existing absolute folder" in bad.problem()
    cfg = _config(tmp_path, DANTE_CHAT_MAX_TURNS="x", DANTE_CHAT_MAX_MINUTES="-3")
    assert cfg.problem() == "" and cfg.max_turns == 30 and cfg.max_minutes == 20


async def test_unconfigured_chat_explains_and_starts_nothing():
    client = FakeClient(None)

    async def factory():
        return client

    chunks = await _collect(DurableHandResponder(ChatTaskConfig({}), factory), "hi")
    assert "not configured" in chunks[0] and client.started == []


async def test_streams_new_steps_once_then_the_answer(tmp_path):
    snaps = [
        {"total": 1, "lines": ["running: ls"]},
        {"total": 2, "lines": ["running: ls", "$ ls -> exit 0"]},
        {"total": 2, "lines": ["running: ls", "$ ls -> exit 0"]},
    ]
    result = {"status": "done", "answer": "two files", "meter_line": "[harness] turn 2"}
    responder, client = _responder(tmp_path, FakeHandle(snaps, result))
    text = "".join(await _collect(responder, "count the files"))
    assert text.count("› running: ls\n") == 1 and text.count("› $ ls -> exit 0\n") == 1
    assert text.endswith("\ntwo files\n\n[harness] turn 2")
    workflow, inp, kwargs = client.started[0]
    assert workflow == "DurableHandWorkflow"
    assert inp.require_sandbox is True and inp.task == "count the files"
    assert inp.model_id == "m" and inp.workdir == str(tmp_path)
    assert kwargs["id"].startswith("chat-")


async def test_non_done_status_is_labelled_and_context_is_carried(tmp_path):
    result = {"status": "budget", "answer": "Stopped: turn budget.", "meter_line": ""}
    responder, client = _responder(tmp_path, FakeHandle([{"total": 0, "lines": []}], result))
    text = "".join(await _collect(responder, "first"))
    assert text.endswith("[budget] Stopped: turn budget.")
    await _collect(responder, "second")
    task = client.started[1][1].task
    assert "- User: first" in task and "[budget] Stopped" in task
    assert task.endswith("Current request:\nsecond")


async def test_cancel_stops_the_stream_and_cancels_the_task(tmp_path):
    handle = FakeHandle([{"total": 0, "lines": []}], None, hang=True)
    responder, _ = _responder(tmp_path, handle)
    cancel = asyncio.Event()
    stream = responder.stream("long job", cancel)
    assert "Task started" in await stream.__anext__()
    cancel.set()
    assert [c async for c in stream] == []
    assert handle.cancelled


async def test_abandoned_stream_cancels_the_task(tmp_path):
    handle = FakeHandle([{"total": 0, "lines": []}], None, hang=True)
    responder, _ = _responder(tmp_path, handle)
    stream = responder.stream("long job", asyncio.Event())
    await stream.__anext__()
    await stream.aclose()
    assert handle.cancelled


def test_build_task_keeps_only_recent_turns():
    earlier = [(f"q{i}", f"a{i}") for i in range(6)]
    task = build_task("now", earlier)
    assert "q2" not in task and "q3" in task and "q5" in task
    assert build_task("alone", []) == "alone"


async def test_cancel_while_the_task_is_being_accepted(tmp_path):
    handle = FakeHandle([{"total": 0, "lines": []}], None, hang=True)
    responder, client = _responder(tmp_path, handle)
    accepting = asyncio.Event()
    start = client.start_workflow

    async def slow_start(*args, **kwargs):
        accepting.set()
        await asyncio.sleep(0.05)
        return await start(*args, **kwargs)

    client.start_workflow = slow_start
    reader = asyncio.ensure_future(_collect(responder, "long job"))
    await accepting.wait()
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert client.started and handle.cancelled


@pytest.mark.parametrize("user_cancels", [True, False])
async def test_unconfirmed_start_is_cancelled_by_id(tmp_path, user_cancels):
    """The server accepted the task, but every reply to the start call was lost."""
    handle = FakeHandle([{"total": 0, "lines": []}], None, hang=True)
    responder, client = _responder(tmp_path, handle)
    accepting = asyncio.Event()
    start = client.start_workflow

    async def lost_reply(*args, **kwargs):
        await start(*args, **kwargs)
        accepting.set()
        await asyncio.sleep(0.05)
        raise ConnectionError("reply lost")

    client.start_workflow = lost_reply
    reader = asyncio.ensure_future(_collect(responder, "long job"))
    await accepting.wait()
    if user_cancels:
        reader.cancel()
    with pytest.raises(asyncio.CancelledError if user_cancels else ConnectionError):
        await reader
    assert client.looked_up == [client.started[0][2]["id"]] and handle.cancelled


@pytest.mark.parametrize("started", [True, False])
async def test_a_second_cancel_does_not_stop_the_cancel_request(tmp_path, started):
    handle = FakeHandle([{"total": 0, "lines": []}], None, hang=True)
    responder, client = _responder(tmp_path, handle)
    requesting = asyncio.Event()

    async def slow_cancel():
        requesting.set()
        await asyncio.sleep(0.05)
        handle.cancelled = True

    async def lost_reply(*args, **kwargs):
        raise ConnectionError("reply lost")

    handle.cancel = slow_cancel
    if not started:
        client.start_workflow = lost_reply
    reader = asyncio.ensure_future(_collect(responder, "long job"))
    if started:
        await asyncio.sleep(0.03)
        reader.cancel()
    await requesting.wait()
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert not handle.cancelled
    await asyncio.sleep(0.1)
    assert handle.cancelled
