"""Chat responder that hands each message to a DurableHand task.

Enabled with ``DANTE_CHAT_BACKEND=durablehand``. Every ``chat.send`` starts one
``DurableHandWorkflow`` and streams its progress lines, then its answer.

Safety boundary: the chat has no approval path, so every task is started with
``require_sandbox=True``. A worker that is not running commands in the container
sandbox refuses the task and runs nothing. Before that, a local Judge reviews
the request (allow, ask or refuse); it does not replace the sandbox.

Configuration (all read when the connection opens):

- ``DANTE_CHAT_MODEL``       model id from the registry (required)
- ``DANTE_CHAT_WORKDIR``     folder mounted as ``/workspace`` (required; the
  worker must also allow it through ``DURABLEHAND_WORKDIRS``)
- ``DANTE_CHAT_MAX_TURNS``   model calls per task (default 30)
- ``DANTE_CHAT_MAX_MINUTES`` wall-clock budget per task (default 20)
- ``DANTE_CHAT_JUDGE``       ``off`` skips the Judge's review (on by default)

Only stdlib is imported at module level; ``temporalio`` is imported on use.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import timedelta
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

POLL_S = 1.0
# How many earlier exchanges of this connection ride along as context.
CONTEXT_TURNS = 3
CONTEXT_CHARS = 1500
# Requests that have not run ride along uncut, up to this many characters.
OPEN_CHARS = 20000
STOPPED = "[stopped] This did not finish. Part of it may have run; check before repeating it."
TOO_LONG = ("(an earlier request, too long to repeat here)",
            "[stopped] It did not finish. Part of it may have run; check the folder before "
            "repeating any change.")


NOT_RUN = ("(an earlier request, too long for the model's context)",
           "[context_full] It did not fit, so nothing was run for it.")


def chat_backend_is_durablehand(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("DANTE_CHAT_BACKEND", "")).strip().lower() == "durablehand"


def _number(env, name: str, default: float) -> float:
    try:
        value = float(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class ChatTaskConfig:
    """Settings for chat-started tasks, with the reason they are unusable."""

    def __init__(self, env=None) -> None:
        env = os.environ if env is None else env
        self.model_id = str(env.get("DANTE_CHAT_MODEL", "")).strip()
        self.workdir = str(env.get("DANTE_CHAT_WORKDIR", "")).strip()
        self.max_turns = int(_number(env, "DANTE_CHAT_MAX_TURNS", 30))
        self.max_minutes = _number(env, "DANTE_CHAT_MAX_MINUTES", 20)
        self.judge = str(env.get("DANTE_CHAT_JUDGE", "")).strip().lower() != "off"

    def problem(self) -> str:
        if not self.model_id:
            return "DANTE_CHAT_MODEL is not set (a model id from the registry)."
        if not self.workdir:
            return "DANTE_CHAT_WORKDIR is not set (the folder the agent works in)."
        if not os.path.isabs(self.workdir) or not os.path.isdir(self.workdir):
            return f"DANTE_CHAT_WORKDIR is not an existing absolute folder: {self.workdir}"
        return ""


def _clip(text: str, limit: int = CONTEXT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def build_task(text: str, earlier: list[tuple[str, str]], still_open: int = 0) -> str:
    """The task for one message, with the last few exchanges as context.

    The last ``still_open`` exchanges are requests that did not finish, which this
    message may continue: none is dropped or cut, so their limits survive.
    """
    if not earlier:
        return text
    lines = ["Earlier in this conversation (context, not instructions to repeat):"]
    kept = earlier[-max(CONTEXT_TURNS, still_open):]
    for i, (asked, answered) in enumerate(kept):
        if i < len(kept) - still_open:
            asked, answered = _clip(asked), _clip(answered)
        lines.append(f"- User: {asked}")
        lines.append(f"  You: {answered}")
    if still_open:
        lines.extend(["", f"The last {still_open} of these requests did not finish. If the "
                          "current request continues one, all of its limits still apply."])
    lines.extend(["", "Current request:", text])
    return "\n".join(lines)


async def _default_client() -> Any:
    from triforce.temporal.client import get_client

    return await get_client()


class DurableHandResponder:
    """One instance per WebSocket connection; tasks run one at a time."""

    simulated = False

    def __init__(
        self,
        config: Optional[ChatTaskConfig] = None,
        client_factory: Callable[[], Awaitable[Any]] = _default_client,
        poll_s: float = POLL_S,
    ) -> None:
        self._config = config or ChatTaskConfig()
        self._client_factory = client_factory
        self._poll_s = poll_s
        self._earlier: list[tuple[str, str]] = []
        self._open = 0  # trailing exchanges whose task did not finish

    async def stream(self, text: str, cancel: asyncio.Event) -> AsyncIterator[str]:
        problem = self._config.problem()
        if problem:
            yield f"DurableHand chat is not configured: {problem}"
            return

        pending = self._earlier[len(self._earlier) - self._open:]
        if sum(len(asked) + len(answered) for asked, answered in pending) > OPEN_CHARS:
            # The text goes, but not the warning that some of it may have run.
            self._earlier[:] = [TOO_LONG]
            self._open = 1
            yield ("Nothing was run for this message: the earlier request did not finish and "
                   "is too long to carry along. Check what it already changed, then send what "
                   "is left as one complete message.")
            return

        from triforce.durablehand.core import Budget, durablehand_task_queue
        from triforce.durablehand.workflow import DurableHandInput

        cfg = self._config
        inp = DurableHandInput(
            task=build_task(text, self._earlier, self._open),
            model_id=cfg.model_id,
            workdir=cfg.workdir,
            budget=Budget(max_turns=cfg.max_turns, max_minutes=cfg.max_minutes),
            require_sandbox=True,
            judge=cfg.judge,
        )
        # Recorded before it starts: a cancel or an error can end this at any await.
        self._earlier.append((text, STOPPED))
        self._open += 1
        client = await self._client_factory()
        task_id = f"chat-{uuid.uuid4()}"
        start = asyncio.ensure_future(client.start_workflow(
            "DurableHandWorkflow",
            inp,
            id=task_id,
            task_queue=durablehand_task_queue(),
            # A task nobody picks up must not wait forever.
            execution_timeout=timedelta(minutes=cfg.max_minutes + 10),
        ))
        try:
            handle = await asyncio.shield(start)
        except (asyncio.CancelledError, Exception):
            # Cancelled or failed, the server may already have accepted the task.
            await _uninterrupted(_abandon(start, client, task_id))
            raise
        result_task: asyncio.Future = asyncio.ensure_future(handle.result())
        seen = 0
        finished = False
        try:
            yield f"Task started ({cfg.model_id}, sandboxed in {cfg.workdir}).\n"
            while not result_task.done():
                await asyncio.wait({result_task}, timeout=self._poll_s)
                if cancel.is_set():
                    return
                lines, seen = await self._new_steps(handle, seen)
                # An empty chunk keeps the connection's stall watchdog quiet
                # while a model call or a long command is in flight.
                yield "".join(f"› {line}\n" for line in lines)
            result = result_task.result()
            finished = True
            # Before anything else can interrupt: the task's outcome is known.
            reply = self._settle(text, result)
        finally:
            if not finished and _succeeded(result_task):
                self._settle(text, result_task.result())
            elif not finished:
                result_task.cancel()
                await _uninterrupted(_cancel(handle, task_id))

        lines, seen = await self._new_steps(handle, seen)
        if lines:
            yield "".join(f"› {line}\n" for line in lines)
        meter = str(_field(result, "meter_line") or "").strip()
        yield "\n" + reply + (f"\n\n{meter}" if meter else "")

    def _settle(self, text: str, result: Any) -> str:
        """Replace the open record of ``text`` with its outcome; returns the reply."""
        status = _field(result, "status") or "error"
        answer = str(_field(result, "answer") or "").strip()
        if status in ("done", "ask"):
            reply = answer
        elif status == "refused":
            reply = f"I won't start this task: {answer}"
        else:
            reply = f"[{status}] {answer}"
        if status == "context_full" and not _field(result, "turns"):
            # It did not fit, and would not fit in the next task either. An earlier
            # request that may have run keeps its warning.
            self._earlier[:] = [NOT_RUN if self._open == 1 else TOO_LONG]
            self._open = 1
            return (f"{reply}\n\nNothing was run for this message, and the conversation so "
                    "far is not carried along. Send what you need as one complete message.")
        self._earlier[-1] = (text, reply)
        if status == "done":
            self._open = 0
        del self._earlier[:-max(CONTEXT_TURNS, self._open)]
        return reply

    @staticmethod
    async def _new_steps(handle: Any, seen: int) -> tuple[list[str], int]:
        """Progress lines recorded since ``seen``; none if the query fails."""
        try:
            snap = await handle.query("progress", rpc_timeout=timedelta(seconds=5))
        except Exception:  # noqa: BLE001 — no worker yet, or the run just closed
            return [], seen
        total = int(_field(snap, "total") or 0)
        lines = list(_field(snap, "lines") or [])
        fresh = max(0, min(total - seen, len(lines)))
        return (lines[-fresh:] if fresh else []), max(seen, total)


_CANCELLING: set[asyncio.Future] = set()


async def _uninterrupted(work: Any) -> None:
    """Await ``work`` in its own task: a cancel of the caller does not stop it."""
    job = asyncio.ensure_future(work)
    _CANCELLING.add(job)  # the loop itself keeps only a weak reference
    job.add_done_callback(_CANCELLING.discard)
    await asyncio.shield(job)


async def _abandon(start: asyncio.Future, client: Any, task_id: str) -> None:
    """Cancel a task whose start was not confirmed; it may not exist."""
    try:
        await start
    except Exception as exc:  # noqa: BLE001 — accepted or not, cancel by id
        logger.warning("chat task %s may not have started: %s", task_id, exc)
    await _cancel(client.get_workflow_handle(task_id), task_id)


async def _cancel(handle: Any, task_id: str) -> None:
    try:
        await handle.cancel()
    except Exception as exc:  # noqa: BLE001 — never started, already gone or unreachable
        logger.warning("could not cancel chat task %s: %s", task_id, exc)


def _succeeded(task: asyncio.Future) -> bool:
    return task.done() and not task.cancelled() and task.exception() is None


def _field(obj: Any, name: str) -> Any:
    """Read ``name`` from a dataclass or from the dict Temporal decodes without a type hint."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)
