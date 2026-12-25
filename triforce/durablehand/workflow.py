"""DurableHandWorkflow — a FreeHand-style loop made durable by Temporal.

Every model call and every shell command is an activity, so a worker crash
resumes from the last *recorded* step. Recovery contract for shell commands
(they are not idempotent):

- ``dh_run_shell`` runs at most once (``maximum_attempts=1``) — never re-run
  automatically after a crash;
- if its outcome is unknown (worker lost, heartbeat/start-to-close timeout,
  cancellation) the model is told so explicitly and must verify state before
  doing anything else. Until a read-only inspection succeeds, nothing else runs.
  On a Windows host, foreground processes die with the worker (Job Object); on
  a POSIX host they may survive it. In the container sandbox a command started
  by ``docker exec`` survives too, so the workflow removes the container after
  an unknown outcome and refuses further commands until the removal is
  confirmed. That removal is itself an activity: it waits for a worker, and
  until then the command can keep running, at most for the container's TTL.

Run it on a host-affine task queue (``DURABLEHAND_TASK_QUEUE``): shell state,
localhost model servers and the desktop belong to one machine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from triforce.durablehand.activities import (
        ApprovalCheck,
        GateDecision,
        LLMTurnRequest,
        LLMTurnResult,
        ModelInfo,
        ShellRequest,
        ShellResult,
        dh_assess_shell,
        dh_judge_request,
        dh_llm_turn,
        dh_resolve_model,
        dh_run_shell,
        boundary_of,
        dh_sandbox_stop,
        dh_verify_approval,
    )
    from triforce.durablehand.core import (
        Budget,
        Meter,
        SentPrompt,
        apply_memory_op,
        build_system_prompt,
        clamp_timeout,
        context_cut,
        context_full_message,
        most_tokens,
        next_prompt,
        profile_for,
        provider_tools,
        render_messages,
        reply_room,
        tool_specs,
    )
    from triforce.durablehand.judge import JUDGE_TIMEOUT_S, JudgeVerdict


@dataclass
class DurableHandInput:
    task: str
    model_id: str
    workdir: str = "."
    shell: str = "PowerShell"
    profile: str | None = None  # override: freehand | scaffold
    budget: Budget = field(default_factory=Budget)
    approval_timeout_minutes: float = 10.0
    # Refuse to run unless the worker runs commands in the container sandbox.
    # Set by callers with no approval path of their own (the UI chat).
    require_sandbox: bool = False
    # Have a local model review the request before anything starts.
    judge: bool = False


@dataclass
class DurableHandResult:
    # done | budget | error | unknown_outcome | context_full | ask | refused
    status: str
    answer: str
    turns: int
    usd: float
    notes: dict[str, str]
    meter_line: str


_LLM_RETRY = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2))
_ONCE = RetryPolicy(maximum_attempts=1)
_PROGRESS_KEEP = 200
#: The final removal outlasts a cancel, so its wait for a free worker slot needs an
#: end too. Past it, the container's own lifetime cleans up.
_FINAL_REMOVAL_DEADLINE = timedelta(minutes=10)


@workflow.defn
class DurableHandWorkflow:
    def __init__(self) -> None:
        self._notes: dict[str, str] = {}
        self._history: list[dict] = []
        self._meter_line = ""
        self._pending_approval: dict | None = None
        self._approval: bool | None = None  # answer for the pending nonce only
        self._call_seq = 0
        self._approval_proof = ""
        # Set when a command's outcome is uncertain (worker lost / timed out);
        # cleared only by a later command that completed with a known result.
        self._needs_inspection = False
        self._sandbox = False
        self._boundary = ""  # sent with every command; workers refuse a mismatch
        self._sandbox_dirty = False  # a container that may still run an old command
        self._progress: list[str] = []  # short human-readable steps, oldest dropped
        self._progress_total = 0

    # -- observability ------------------------------------------------------
    @workflow.query
    def meter(self) -> str:
        return self._meter_line

    @workflow.query
    def progress(self) -> dict:
        """Steps so far: ``total`` ever recorded and the most recent ``lines``."""
        return {"total": self._progress_total, "lines": list(self._progress)}

    @workflow.query
    def notes(self) -> dict[str, str]:
        return dict(self._notes)

    @workflow.query
    def pending_approval(self) -> dict | None:
        return self._pending_approval

    def _step(self, text: str) -> None:
        line = " ".join(str(text).split())
        self._progress.append(line if len(line) <= 200 else line[:197] + "...")
        self._progress_total += 1
        del self._progress[:-_PROGRESS_KEEP]

    # -- human / Judge approval of an escalated command ----------------------
    @workflow.signal
    def approve(self, call_id: str, approved: bool, proof: str = "") -> None:
        """Approve or reject the command currently in ``pending_approval``.

        ``call_id`` is a workflow-generated one-time nonce bound to the exact
        command + working directory shown in ``pending_approval``. A stale,
        reused or mismatched id is ignored, and the answer is consumed once.
        An approval (not a rejection) must carry ``proof`` =
        ``approval_proof(DURABLEHAND_APPROVAL_SECRET, call_id, command, workdir)``;
        it is verified on the worker, so reaching Temporal is not enough.
        """
        if self._pending_approval and self._pending_approval.get("call_id") == call_id:
            self._approval = approved
            self._approval_proof = proof

    @workflow.signal
    def resolve_recovery(self, note: str = "") -> None:
        """A person confirms the state after an uncertain command was checked."""
        self._needs_inspection = False
        self._history.append({"role": "user",
                              "content": f"[operator] uncertain outcome resolved. {note}"})

    @workflow.run
    async def run(self, inp: DurableHandInput) -> DurableHandResult:
        info: ModelInfo = await workflow.execute_activity(
            dh_resolve_model, inp.model_id,
            start_to_close_timeout=timedelta(seconds=30), retry_policy=_LLM_RETRY,
        )
        self._sandbox = info.sandbox_network is not None
        self._boundary = boundary_of(info.sandbox_network)
        if inp.require_sandbox and not self._sandbox:
            return self._result(
                "error",
                "This task requires the container sandbox, and the worker is not "
                "running with DURABLEHAND_SANDBOX=docker. Nothing was run.",
                Meter(cost_per_1k=info.cost_per_1k, started_at=workflow.now().timestamp()),
            )
        # Before any container or agent model call. An unsupported model is
        # refused by the loop without either, so there is nothing to review.
        if inp.judge and info.supported:
            stopped = await self._review(inp, info)
            if stopped:
                return stopped
        if not self._sandbox:
            return await self._loop(inp, info)
        try:
            return await self._loop(inp, info)
        finally:
            # Best effort: the container also exits on its own after its TTL.
            # A cancel that arrives now must not cancel the removal.
            stop = asyncio.ensure_future(workflow.execute_activity(
                dh_sandbox_stop, "", start_to_close_timeout=timedelta(seconds=90),
                schedule_to_close_timeout=_FINAL_REMOVAL_DEADLINE,
                retry_policy=RetryPolicy(maximum_attempts=2),
            ))
            while not stop.done():
                try:
                    await asyncio.shield(stop)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001
                    break

    async def _review(self, inp: DurableHandInput,
                      info: ModelInfo) -> DurableHandResult | None:
        """One Judge verdict on the request. None only for an explicit allow."""
        self._step("judge: reviewing the request")
        try:
            review: JudgeVerdict = await workflow.execute_activity(
                dh_judge_request, inp.task,
                start_to_close_timeout=timedelta(seconds=JUDGE_TIMEOUT_S + 30),
                retry_policy=_ONCE,
            )
        except ActivityError as exc:
            if is_cancelled_exception(exc):
                raise
            review = JudgeVerdict(
                "unavailable", "the review did not finish. Check that the worker is "
                "running the current version, then send the message again")
        meter = Meter(cost_per_1k=info.cost_per_1k, started_at=workflow.now().timestamp())
        if review.verdict == "allow":
            self._step(f"judge: allow - {review.reason}")
            return None
        if review.verdict == "refuse":
            self._step(f"judge: refuse - {review.reason}")
            return self._result("refused", review.reason or "The request is clearly harmful.",
                                meter)
        if review.verdict == "ask" and review.question.strip():
            self._step("judge: ask - one detail is missing")
            return self._result("ask", review.question, meter)
        if review.verdict == "too_long":
            self._step("judge: the request does not fit in its context")
            return self._result("context_full", review.reason, meter)
        self._step("judge: unavailable")
        why = (review.reason if review.verdict == "unavailable"
               else "it returned no usable verdict")
        return self._result(
            "error",
            f"The Judge could not review this request, so nothing was run: {why}. "
            "(DANTE_CHAT_JUDGE=off on the UI server turns the review off.)",
            meter,
        )

    async def _loop(self, inp: DurableHandInput, info: ModelInfo) -> DurableHandResult:
        meter = Meter(cost_per_1k=info.cost_per_1k, started_at=workflow.now().timestamp())
        if not info.supported:
            return self._result(
                "error",
                f"provider {info.provider!r} cannot round-trip tool calls yet; "
                "use an LM Studio model (see design §4)",
                meter,
            )
        profile = profile_for(info.tags, inp.profile)
        tools = provider_tools(info.provider, tool_specs(profile))
        self._history.append({"role": "user", "content": inp.task})
        window = info.loaded_context  # None: unknown, nothing is checked
        sent = SentPrompt()

        while True:
            stop = self._admission(meter, inp.budget)
            if stop:
                return self._stopped("budget", f"Stopped: {stop}.", meter)

            if info.sandbox_network is None:
                system = build_system_prompt(profile, self._notes, inp.shell, inp.workdir)
            else:
                system = build_system_prompt(profile, self._notes, "sh, Linux",
                                             "/workspace", info.sandbox_network)
            messages = render_messages(info.provider, system, self._history)
            need = counted = 0
            if window:
                base, added = next_prompt(sent, messages, tools)
                need = base + most_tokens(added)
                if need + reply_room(window) > window:  # may not fit: count it
                    need = base
                    if base + reply_room(window) <= window:
                        probe: LLMTurnResult = await workflow.execute_activity(
                            dh_llm_turn,
                            LLMTurnRequest(info.model_id,
                                           [{"role": "user", "content": added}],
                                           max_tokens=1),
                            start_to_close_timeout=self._llm_timeout(meter, inp.budget),
                            retry_policy=_LLM_RETRY,
                        )
                        if not probe.overflow:  # a refused request used nothing
                            meter.spend(probe.usage)
                        self._meter_line = meter.status_line(workflow.now().timestamp(), window)
                        # Another instance may answer next: keep the smaller size.
                        window = min(window, probe.loaded_context or window)
                        counted = int(probe.usage.get("input") or 0)
                        if probe.overflow:  # the new text alone is longer than the window
                            need += window
                        else:  # no count reported: assume the most it can be
                            need += counted or most_tokens(added)
                        stop = self._admission(meter, inp.budget)
                        if stop:
                            return self._stopped("budget", f"Stopped: {stop}.", meter)
                    if need + reply_room(window) > window:
                        return self._context_full(
                            window, info, meter,
                            f"the next prompt (up to {need} tokens) leaves no room "
                            "for a reply")
            turn: LLMTurnResult = await workflow.execute_activity(
                dh_llm_turn,
                LLMTurnRequest(info.model_id, messages, tools,
                               size_known=bool(window)),
                start_to_close_timeout=self._llm_timeout(meter, inp.budget),
                retry_policy=_LLM_RETRY,
            )
            if not turn.overflow:  # a refused request used nothing and is no turn
                meter.record(turn.usage)
            if (window and turn.loaded_context and not turn.overflow
                    and turn.loaded_context < min(window, need)):
                # A smaller instance answered than the one checked, so the prompt may
                # have been cut. Drop the answer and check again for that size.
                window = turn.loaded_context
                self._meter_line = meter.status_line(workflow.now().timestamp(), window)
                continue
            confirmed = turn.loaded_context or not window
            window = turn.loaded_context or window
            # Provider call ids are untrusted (may repeat): the workflow owns ids.
            for c in turn.tool_calls:
                self._call_seq += 1
                c["id"] = f"dh_{self._call_seq}"
            self._history.append({"role": "assistant", "content": turn.text,
                                  "tool_calls": turn.tool_calls})
            self._meter_line = meter.status_line(workflow.now().timestamp(),
                                                 window or info.context_window)

            # Before anything in the answer is used: it may come from a cut prompt.
            used = int(turn.usage.get("input") or 0)
            if window:
                why = None
                if turn.overflow:
                    why = "the server refused the prompt as too long"
                elif used and context_cut(sent, messages, tools, window, used,
                                         counted):
                    why = (f"the server read only {used} prompt tokens of a longer "
                           "conversation, so part of it was dropped and the answer "
                           "was not acted on")
                elif (turn.finish_reason == "length"
                      and used + int(turn.usage.get("output") or 0) >= window):
                    why = "the reply was stopped because the context filled up"
                if why:
                    return self._context_full(window, info, meter, why)
                if not confirmed:
                    # The model may have been reloaded smaller and the prompt cut.
                    return self._stopped("error", "Stopped: the model server no longer "
                                         "reports the loaded context size, so the last "
                                         "answer could not be checked and was not acted "
                                         "on. Check LM Studio, then run the task again.",
                                         meter)
            if used:
                sent = SentPrompt(system, len(messages) - 1, used)

            if not turn.tool_calls:
                if self._needs_inspection:
                    # The model finished without inspecting the state after an
                    # uncertain command: do not report success.
                    return self._result(
                        "unknown_outcome",
                        "A command's outcome is unknown and was never verified. "
                        f"Model's unverified answer: {turn.text}",
                        meter,
                    )
                return self._result("done", turn.text, meter)

            barrier: str | None = None
            if self._needs_inspection and len(turn.tool_calls) > 1:
                barrier = ("state is unverified after an uncertain command: run ONE "
                           "inspection command per turn until it is verified")
                # the first call is still allowed to run as the inspection
                first_free = True
            else:
                first_free = False
            for call in turn.tool_calls:
                stop = self._admission(meter, inp.budget, before_action=True)
                if barrier and first_free:
                    first_free = False
                    result = await self._run_tool(call, inp, profile, meter)
                elif barrier:
                    # Recovery barrier: nothing else runs until the model has seen
                    # the unknown outcome and re-inspected the state.
                    result = f"not run: {barrier}"
                elif stop:
                    result = f"not run: {stop}"
                else:
                    result = await self._run_tool(call, inp, profile, meter)
                    if result.startswith(("OUTCOME UNKNOWN", "TIMED OUT")):
                        barrier = "an earlier command in this turn has an uncertain outcome"
                self._history.append({"role": "tool", "tool_call_id": call["id"],
                                      "name": call["name"], "content": result})
                self._step_for(call, result)

            self._meter_line = meter.status_line(workflow.now().timestamp(),
                                                 window or info.context_window)
            # The meter rides on the last tool result so every provider sees it.
            self._history[-1]["content"] += "\n" + self._meter_line

    def _step_for(self, call: dict, result: str) -> None:
        """One progress line per tool call: what was asked and how it ended."""
        args = call.get("args") or {}
        outcome = result.split("\n", 1)[0]
        if call.get("name") == "shell":
            self._step(f"$ {args.get('command', '')}  ->  {outcome}")
        elif call.get("name") == "memory":
            self._step(f"note {args.get('op', '')} {args.get('key', '')}".rstrip())
        else:
            self._step(f"{call.get('name')}: {outcome}")

    def _remaining_s(self, meter: Meter, budget: Budget) -> float | None:
        if budget.max_minutes is None:
            return None
        return budget.max_minutes * 60 - (workflow.now().timestamp() - meter.started_at)

    def _llm_timeout(self, meter: Meter, budget: Budget) -> timedelta:
        left = self._remaining_s(meter, budget)
        return timedelta(seconds=360.0 if left is None else max(5.0, min(360.0, left)))

    def _admission(self, meter: Meter, budget: Budget, before_action: bool = False) -> str | None:
        """Budget check before every model call and every action."""
        now = workflow.now().timestamp()
        if before_action:
            # The turn budget limits model calls, not the actions of the current turn.
            budget = Budget(max_turns=10**9, max_usd=budget.max_usd,
                            max_minutes=budget.max_minutes)
        stop = meter.exceeded(budget, now)
        if stop:
            return stop
        if budget.max_usd is not None and meter.cost_per_1k > 0 and not meter.usage_known:
            return "cost budget cannot be enforced: the provider stopped reporting usage"
        return None

    async def _run_tool(self, call: dict, inp: DurableHandInput, profile: str,
                        meter: Meter) -> str:
        name, args = call.get("name"), call.get("args") or {}
        if name == "memory":
            self._notes, msg = apply_memory_op(self._notes, args)
            return msg
        if name != "shell":
            return f"error: unknown tool {name!r}; available: shell, memory"

        command = str(args.get("command", "")).strip()
        if not command:
            return "error: shell needs a command"
        remaining = self._remaining_s(meter, inp.budget)
        req = ShellRequest(command, inp.workdir,
                           clamp_timeout(args.get("timeout_s"), profile, remaining),  # type: ignore[arg-type]
                           str(args.get("purpose", "")), inp.task, self._boundary)

        if self._sandbox_dirty and not await self._reset_sandbox():
            return ("not run: the sandbox container from a command with an unknown "
                    "outcome could not be removed, and it may still be changing files. "
                    "No command runs until it is gone.")
        gate: GateDecision = await workflow.execute_activity(
            dh_assess_shell, req,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=_LLM_RETRY,
        )
        if gate.verdict == "deny":
            return f"refused by safety gate: {gate.reason}"
        if self._needs_inspection and not gate.read_only:
            # After an uncertain command only read-only inspection may run: neither
            # an approval nor the sandbox (which allows everything) may repeat a
            # possibly half-done mutation or destroy the evidence of its outcome.
            return ("not run: a previous command has an unknown outcome. Only a simple "
                    "read-only inspection command can run until the state is verified "
                    "(or an operator sends resolve_recovery).")
        if gate.verdict == "escalate":
            nonce = str(workflow.uuid4())
            self._approval = None
            self._pending_approval = {"call_id": nonce, "command": command,
                                      "workdir": inp.workdir, "reason": gate.reason}
            self._step(f"waiting for approval: {command}")
            # Never let one approval wait consume the whole time budget.
            wait_s = inp.approval_timeout_minutes * 60
            if remaining is not None:
                wait_s = max(1.0, min(wait_s, remaining * 0.5))
            try:
                await workflow.wait_condition(lambda: self._approval is not None,
                                              timeout=timedelta(seconds=wait_s))
            except TimeoutError:
                return (f"not run: needs approval ({gate.reason}) and none arrived in "
                        f"{wait_s / 60:.1f} min; try a different, clearly safe command "
                        "or explain what approval you need")
            finally:
                approved, self._approval = self._approval, None  # consume once
                proof, self._approval_proof = self._approval_proof, ""
                self._pending_approval = None
            if not approved:
                return f"not run: approval denied ({gate.reason})"
            authentic: bool = await workflow.execute_activity(
                dh_verify_approval, ApprovalCheck(nonce, command, inp.workdir, proof),
                start_to_close_timeout=timedelta(seconds=15), retry_policy=_LLM_RETRY,
            )
            if not authentic:
                return ("not run: the approval could not be authenticated (missing or "
                        "wrong proof, or no approval secret configured on the worker)")

        # The gate and the approval wait took time: re-check the budget and
        # re-clamp the timeout against what is actually left now.
        stop = self._admission(meter, inp.budget, before_action=True)
        if stop:
            return f"not run: {stop}"
        req.timeout_s = clamp_timeout(req.timeout_s, profile,  # type: ignore[arg-type]
                                      self._remaining_s(meter, inp.budget))

        self._step(f"running: {command}")
        try:
            res: ShellResult = await workflow.execute_activity(
                dh_run_shell, req,
                start_to_close_timeout=timedelta(seconds=req.timeout_s + 30),
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=_ONCE,  # side effects: never re-run automatically
            )
        except ActivityError as exc:
            if is_cancelled_exception(exc):
                raise  # the task was cancelled: end it, do not report to the model
            self._needs_inspection = True
            reset = ""
            if self._sandbox:
                # The command may still be running inside the container: remove
                # it so nothing keeps changing files next to the next command.
                self._sandbox_dirty = True
                reset = (" The sandbox container was removed: anything installed or "
                         "changed outside /workspace is gone."
                         if await self._reset_sandbox() else
                         " The sandbox container could not be removed: the command may "
                         "still be running in it, and no command runs until it is gone.")
            return (
                "OUTCOME UNKNOWN: the command may or may not have run (worker lost or "
                f"timed out: {exc.cause or exc}). Inspect the current state before "
                "doing anything else; do not assume it succeeded or failed." + reset
            )
        if res.timed_out:
            self._needs_inspection = True
            return ("TIMED OUT: the command was killed and may have partially run. "
                    f"Inspect the current state before continuing.\n{res.output}")
        if res.exit_code == 0 and gate.read_only:
            # Only a successful read-only inspection clears the barrier; a failed,
            # refused or mutating command does not. In the sandbox every command
            # is allowed, so the gate reports read-only separately.
            self._needs_inspection = False
        return f"exit {res.exit_code}\n{res.output}"

    async def _reset_sandbox(self) -> bool:
        """Remove the task container; True only when its absence was confirmed."""
        try:
            await workflow.execute_activity(
                dh_sandbox_stop, "", start_to_close_timeout=timedelta(seconds=120),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception as exc:  # noqa: BLE001
            if is_cancelled_exception(exc):
                raise
            return False
        self._sandbox_dirty = False
        return True

    def _context_full(self, window: int, info: ModelInfo, meter: Meter,
                      why: str) -> DurableHandResult:
        return self._stopped("context_full", context_full_message(
            window, info.base_id or info.model_id, why), meter)

    def _stopped(self, status: str, answer: str, meter: Meter) -> DurableHandResult:
        if self._needs_inspection:
            return self._result("unknown_outcome", "A command's outcome is unknown and was "
                                f"never verified. {answer}", meter)
        return self._result(status, answer, meter)

    def _result(self, status: str, answer: str, meter: Meter) -> DurableHandResult:
        return DurableHandResult(status, answer, meter.turns, round(meter.usd, 6),
                                 dict(self._notes), self._meter_line)
