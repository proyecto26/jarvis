"""DurableHand activities — every non-deterministic step lives here.

- ``dh_judge_request`` one review of the request by a local model (opt-in)
- ``dh_llm_turn``     one model call through the router's provider layer
- ``dh_assess_shell`` System-One decision + ActionGate for a shell command
- ``dh_run_shell``    run one command with heartbeats and a hard timeout
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from triforce.durablehand.core import context_full_message, truncate_middle
from triforce.durablehand.judge import (
    DEFAULT_JUDGE_MODEL,
    JUDGE_MAX_TOKENS,
    JUDGE_SCHEMA,
    JUDGE_TIMEOUT_S,
    JudgeVerdict,
    judge_messages,
    parse_verdict,
)


#: Providers whose adapter round-trips tool calls + tool results natively.
#: The Gemini adapter flattens history to text today (see design §4).
SUPPORTED_PROVIDERS = frozenset({"lmstudio"})


@dataclass
class ModelInfo:
    model_id: str
    provider: str
    tags: list[str]
    cost_per_1k: float
    context_window: int
    supported: bool
    #: Docker network mode when commands run in the container sandbox, else None.
    sandbox_network: str | None = None
    #: Context size the model is loaded with, when the server reports it.
    loaded_context: int | None = None
    base_id: str = ""  # the provider's name for the model


@dataclass
class LLMTurnRequest:
    model_id: str
    messages: list[dict]
    tools: list[dict] = field(default_factory=list)
    temperature: float = 0.2
    max_tokens: int = 4096
    #: The loaded size is known, so the lookup after this turn must not fail easily.
    size_known: bool = False


@dataclass
class LLMTurnResult:
    text: str
    tool_calls: list[dict]
    usage: dict
    provider: str
    #: Loaded context of the instance that served this turn; None when unknown.
    loaded_context: int | None = None
    finish_reason: str = ""
    #: The server refused the prompt as longer than its context.
    overflow: bool = False


@dataclass
class ShellRequest:
    command: str
    workdir: str
    timeout_s: int
    purpose: str = ""
    task: str = ""  # the user's original task: trusted scope for the gate
    #: Where the task expects its commands to run (see ``boundary_of``). A worker
    #: whose own boundary differs refuses; empty never matches.
    boundary: str = ""


@dataclass
class ShellResult:
    output: str
    exit_code: int
    timed_out: bool = False


@dataclass
class GateDecision:
    verdict: str  # allow | escalate | deny
    reason: str
    destructive: bool = False
    #: True only for a command the read-only allowlist accepts. A successful
    #: read-only command is what clears the barrier after an uncertain outcome.
    read_only: bool = False


SANDBOX_WORKDIR = "/workspace"


def sandbox_enabled() -> bool:
    """``DURABLEHAND_SANDBOX=docker``: every command runs in a throwaway container
    with only the working directory mounted. The container is the safety
    boundary, so commands are not gated or approved one by one."""
    return os.getenv("DURABLEHAND_SANDBOX", "").strip().lower() == "docker"


def sandbox_image() -> str:
    return os.getenv("DURABLEHAND_SANDBOX_IMAGE", "").strip() or "python:3.12-slim"


def sandbox_network() -> str:
    """Docker network mode for the sandbox. Default ``none``: a command can
    damage the mounted folder but cannot send its contents anywhere."""
    return os.getenv("DURABLEHAND_SANDBOX_NETWORK", "").strip() or "none"


def boundary_of(network: str | None) -> str:
    """Names where commands run: ``host``, or ``docker:<network>``. The network is
    included because gaining one weakens the boundary the task started with."""
    return "host" if network is None else f"docker:{network}"


def boundary_problem(expected: str) -> str:
    """Why this worker may not handle a command of a task that started with
    ``expected``; "" when it may. Any worker on the queue can receive any
    command, so each one compares the task's boundary with its own settings."""
    actual = boundary_of(sandbox_network() if sandbox_enabled() else None)
    if expected == actual:
        return ""
    return (f"the task's execution boundary is {expected or 'not stated'} but this worker's "
            f"is {actual}; all workers on a queue need the same DURABLEHAND_SANDBOX settings")


def sandbox_workdir_ok(workdir: str) -> bool:
    """The path goes into a ``--mount`` spec, whose fields are split on commas:
    a folder name with ``,`` ``=`` ``"`` or a line break could add mount options."""
    real = os.path.realpath(workdir)
    return not any(c in real for c in ',="\n\r')


def sandbox_ttl_s() -> int:
    """Upper bound on a task container's life: it exits on its own even if the
    worker dies before stopping it."""
    try:
        return max(60, int(os.getenv("DURABLEHAND_SANDBOX_TTL_S", "14400")))
    except ValueError:
        return 14400


#: Numeric uid:gid, neither of them 0: with gid 0 a command could leave a file
#: that is setgid to the root group in the mounted folder.
_USER_RE = re.compile(r"^[1-9]\d*:[1-9]\d*$")


def sandbox_user() -> str | None:
    """Run container commands as the worker's own user on POSIX. As root, a
    command could leave a setuid-root file in the mounted folder, and without
    ``CAP_DAC_OVERRIDE`` root cannot write to a folder the user owns. Docker
    Desktop on Windows maps ownership itself, so nothing is passed there.

    ``DURABLEHAND_SANDBOX_USER=uid:gid`` names the user for a worker that runs
    as root; see :func:`sandbox_user_problem`."""
    if not hasattr(os, "getuid"):
        return None
    return os.getenv("DURABLEHAND_SANDBOX_USER", "").strip() or f"{os.getuid()}:{os.getgid()}"


def sandbox_user_problem() -> str:
    """Why the sandbox may not start, or "" when its user is acceptable. The
    container never runs as root on POSIX, also when the worker itself does."""
    user = sandbox_user()
    if user is None or _USER_RE.match(user):
        return ""
    return ("the sandbox would run as root or as an invalid user; set "
            "DURABLEHAND_SANDBOX_USER to a numeric uid:gid, neither of them 0, that can write "
            "to the working directory")


def sandbox_name(workflow_id: str, run_id: str) -> str:
    """One container per workflow run."""
    import hashlib

    digest = hashlib.sha256(f"{workflow_id}\x00{run_id}".encode()).hexdigest()[:20]
    return f"durablehand-{digest}"


def sandbox_start_argv(workdir: str, name: str) -> list[str]:
    """Start the task's container. It only sleeps; commands arrive by ``docker exec``."""
    if not sandbox_workdir_ok(workdir):
        raise ValueError("working directory path is not safe to mount")
    if sandbox_user_problem():
        raise ValueError(sandbox_user_problem())
    user = sandbox_user()
    # A non-root user has no home in the image; tools that write there use /tmp.
    as_user = ["--user", user, "--env", "HOME=/tmp"] if user else []
    return [
        "docker", "run", "--detach", "--rm", "--name", name, *as_user,
        "--network", sandbox_network(),
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", os.getenv("DURABLEHAND_SANDBOX_PIDS", "512"),
        "--memory", os.getenv("DURABLEHAND_SANDBOX_MEMORY", "4g"),
        "--cpus", os.getenv("DURABLEHAND_SANDBOX_CPUS", "4"),
        "--mount", f"type=bind,source={os.path.realpath(workdir)},target={SANDBOX_WORKDIR}",
        "--workdir", SANDBOX_WORKDIR,
        sandbox_image(), "sleep", str(sandbox_ttl_s()),
    ]


def sandbox_exec_argv(command: str, name: str) -> list[str]:
    # The read-only policy counts on git not running repository-configured
    # helpers (fsmonitor, pager, hooks); the same guard has to hold in the container.
    from triforce.decision.shell_policy import SAFE_GIT_ENV

    guard = dict(SAFE_GIT_ENV, GIT_CONFIG_VALUE_2="/dev/null")
    env = [x for k, v in guard.items() for x in ("--env", f"{k}={v}")]
    return ["docker", "exec", *env, "--workdir", SANDBOX_WORKDIR, name, "sh", "-c", command]


async def _docker(*args: str, timeout: float = 120.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "docker did not answer in time"
    return proc.returncode or 0, out.decode("utf-8", "replace").strip()


async def sandbox_ensure(workdir: str, name: str) -> tuple[bool, str]:
    """Make sure the task's container is running. Returns (started_now, error)."""
    code, out = await _docker("inspect", "-f", "{{.State.Running}} {{.HostConfig.NetworkMode}}",
                              name, timeout=30)
    # A container left by a worker with another network setting is replaced.
    if code == 0 and out == f"true {sandbox_network()}":
        return False, ""
    await _docker("rm", "-f", name, timeout=60)
    # A first run may have to pull the image.
    code, out = await _docker(*sandbox_start_argv(workdir, name)[1:], timeout=900)
    return True, ("" if code == 0 else f"could not start the sandbox container: {out[-400:]}")


@activity.defn
async def dh_sandbox_stop(_: str = "") -> None:
    """Remove this workflow run's container and confirm it is gone. Raises when
    that cannot be established: the caller must not treat the sandbox as clean."""
    info = activity.info()
    name = sandbox_name(info.workflow_id, info.workflow_run_id)
    await _docker("rm", "-f", name, timeout=60)
    # `rm -f` also fails for a container that never existed, so its exit code
    # says nothing; `inspect` answering "no such" is the proof of absence.
    code, out = await _docker("inspect", "-f", "{{.State.Status}}", name, timeout=30)
    if not (code not in (0, -1) and "no such" in out.lower()):
        raise ApplicationError(f"the sandbox container is still present or docker did "
                               f"not answer: {out[-200:]}")


def shell_argv(command: str) -> list[str]:
    if platform.system() == "Windows":
        exe = "pwsh" if _which("pwsh") else "powershell"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", command]
    return ["bash", "-lc", command]


def shell_label() -> str:
    return "PowerShell" if platform.system() == "Windows" else "bash"


def _which(name: str) -> bool:
    import shutil

    return shutil.which(name) is not None


@activity.defn
async def dh_resolve_model(model_id: str) -> ModelInfo:
    from triforce.llm.registry import get_registry

    m = get_registry().get(model_id)
    if m is None:
        raise ApplicationError(f"unknown model id {model_id!r}", non_retryable=True)
    loaded = None
    if m.provider in SUPPORTED_PROVIDERS:
        from triforce.llm.providers.registry import get_provider

        loaded = await _loaded_context(get_provider(m.provider), m.base_id)
    return ModelInfo(m.id, m.provider, sorted(m.tags), m.cost_per_1k_tokens_usd,
                     m.context_window, m.provider in SUPPORTED_PROVIDERS,
                     sandbox_network() if sandbox_enabled() else None, loaded,
                     m.base_id)


async def _loaded_context(provider: Any, served_model: str, tries: int = 1) -> int | None:
    lookup = getattr(provider, "loaded_context", None)
    if lookup is None or not served_model:
        return None
    for left in reversed(range(tries)):
        size = await asyncio.to_thread(lookup, served_model)
        if size or not left:
            return size
        await asyncio.sleep(1)


#: What LM Studio (llama.cpp) says when even a cut prompt does not fit.
_TOO_LONG = re.compile(r"exceeds the available context size \((\d+) tokens\)")


def _refused_for_size(exc: Exception) -> int | None:
    """The loaded context size, when the server refused a prompt for its length."""
    response = getattr(exc, "response", None)
    found = _TOO_LONG.search(getattr(response, "text", "") or "")
    return int(found[1]) if found and getattr(response, "status_code", None) == 400 else None


@activity.defn
async def dh_judge_request(task: str) -> JudgeVerdict:
    """Review a request with a local model. Every failure is returned as
    ``unavailable`` rather than raised, so no chat text reaches a log line."""
    from triforce.llm.providers.registry import get_provider
    from triforce.llm.registry import get_registry

    model_id = os.getenv("DANTE_JUDGE_MODEL", "").strip() or DEFAULT_JUDGE_MODEL
    model = get_registry().get(model_id)
    if model is None:
        return JudgeVerdict("unavailable", f"DANTE_JUDGE_MODEL {model_id!r} is not in "
                            "triforce/llm/models.yaml. Set it on the worker to a local "
                            "LM Studio model id")
    if not model.is_local or model.provider != "lmstudio":
        return JudgeVerdict("unavailable", f"DANTE_JUDGE_MODEL {model_id!r} is not a local "
                            "LM Studio model, and the Judge uses no other kind. "
                            f"Set it on the worker to one such as {DEFAULT_JUDGE_MODEL}")
    fix = (f"Start the LM Studio server, check that {model.base_id} is installed (`lms ls`) "
           "and that the worker's LMSTUDIO_BASE_URL points to it")
    provider = get_provider(model.provider)
    if provider is None:
        return JudgeVerdict("unavailable", "the LM Studio provider is not available on the worker")
    params = {"temperature": 0, "max_tokens": JUDGE_MAX_TOKENS,
              "timeout_seconds": JUDGE_TIMEOUT_S, "response_schema": JUDGE_SCHEMA,
              "response_schema_name": "judge_verdict"}
    try:
        resp = await asyncio.wait_for(
            asyncio.to_thread(provider.generate, model.base_id, judge_messages(task), None,
                              params),
            JUDGE_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 — fail closed, whatever went wrong
        if isinstance(exc, asyncio.TimeoutError) or "Timeout" in type(exc).__name__:
            return JudgeVerdict("unavailable",
                                f"the model did not answer within {JUDGE_TIMEOUT_S:g} s. {fix}")
        window = _refused_for_size(exc)
        if window:
            return JudgeVerdict("too_long", context_full_message(
                window, model.base_id, "the Judge cannot read this whole request, so "
                "nothing was run"))
        # The type only: an exception message may quote the request.
        return JudgeVerdict("unavailable",
                            f"the model call failed ({type(exc).__name__}). {fix}")
    return parse_verdict(resp.text)


@activity.defn
async def dh_llm_turn(req: LLMTurnRequest) -> LLMTurnResult:
    from triforce.llm.providers.registry import get_provider
    from triforce.llm.registry import get_registry

    model = get_registry().get(req.model_id)
    if model is None:
        raise ApplicationError(f"unknown model id {req.model_id!r}", non_retryable=True)
    provider = get_provider(model.provider)
    if provider is None:
        raise ApplicationError(f"provider {model.provider!r} unavailable", non_retryable=True)
    try:
        resp = await asyncio.to_thread(
            provider.generate,
            model.base_id,
            req.messages,
            req.tools or None,
            {"temperature": req.temperature, "max_tokens": req.max_tokens,
             "timeout_seconds": 300},
        )
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(
            exc, "code", None
        )
        window = _refused_for_size(exc)
        if window:
            return LLMTurnResult("", [], {}, model.provider, window, overflow=True)
        if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
            raise ApplicationError(f"{type(exc).__name__}: {exc}", non_retryable=True) from exc
        raise
    calls = []
    for i, fc in enumerate(resp.function_calls):
        calls.append({
            "id": fc.get("id") or f"call_{i}",  # the workflow re-ids every call
            "name": fc.get("name", ""),
            "args": fc.get("args") or {},
        })
    raw = resp.raw or {}
    return LLMTurnResult(
        text=resp.text, tool_calls=calls, usage=dict(resp.usage), provider=model.provider,
        # Only the instance named in the response: the same model may be loaded twice.
        loaded_context=await _loaded_context(provider, raw.get("served_model", ""),
                                             3 if req.size_known else 1),
        finish_reason=raw.get("finish_reason", ""),
    )


@activity.defn
async def dh_assess_shell(req: ShellRequest) -> GateDecision:
    from triforce.decision import assess_shell_command

    if problem := boundary_problem(req.boundary):
        return GateDecision("deny", problem)
    if not os.path.isdir(req.workdir):
        return GateDecision("deny", f"working directory does not exist: {req.workdir}")
    if not workdir_allowed(req.workdir):
        return GateDecision("deny", "working directory is outside the roots allowed on "
                                    "this worker (DURABLEHAND_WORKDIRS)")
    if sandbox_enabled():
        if not sandbox_workdir_ok(req.workdir):
            return GateDecision("deny", "working directory path contains characters "
                                        "that are not safe to mount (, = \" or a line break)")
        if sandbox_user_problem():
            return GateDecision("deny", sandbox_user_problem())
        from triforce.decision.shell_policy import is_auto_allowable

        read_only, _ = is_auto_allowable(req.command, os.path.abspath(req.workdir))
        return GateDecision("allow", "runs in the container sandbox", read_only=read_only)
    result = await asyncio.to_thread(
        assess_shell_command, req.command, req.purpose, None, None,
        os.path.abspath(req.workdir), req.task,
    )
    return GateDecision(result.verdict.value, result.reason, result.destructive,
                        read_only=result.verdict.value == "allow")


def workdir_allowed(workdir: str) -> bool:
    """A workflow may only use a working directory under a root the worker's
    operator configured (``DURABLEHAND_WORKDIRS``, os.pathsep-separated; default:
    the worker's own start directory). Whoever can start a workflow must not be
    able to point the agent at an arbitrary folder."""
    roots = [r for r in os.getenv("DURABLEHAND_WORKDIRS", "").split(os.pathsep) if r.strip()]
    roots = roots or [os.getcwd()]
    try:
        real = os.path.realpath(workdir)
        return any(
            os.path.commonpath([os.path.realpath(r), real]) == os.path.realpath(r) for r in roots
        )
    except (ValueError, OSError):
        return False


@dataclass
class ApprovalCheck:
    call_id: str
    command: str
    workdir: str
    proof: str


@activity.defn
async def dh_verify_approval(req: ApprovalCheck) -> bool:
    """Authenticate an approval. Reaching Temporal is not authority to approve:
    the approver must hold the secret configured on the worker. Without a
    configured secret no approval is accepted (escalated commands do not run)."""
    import hmac

    from triforce.durablehand.core import approval_proof

    secret = os.getenv("DURABLEHAND_APPROVAL_SECRET", "")
    if len(secret) < 16 or not req.proof:
        return False
    expected = approval_proof(secret, req.call_id, req.command, req.workdir)
    return hmac.compare_digest(expected, req.proof)


_JOB: Any = None  # process-wide Job Object handle (Windows); must stay alive
_CONTAINED: bool | None = None


def ensure_containment() -> bool:
    """Bind every child of this worker to the worker's lifetime. Fail closed.

    Windows: the worker process itself joins a Job Object with
    KILL_ON_JOB_CLOSE *before* any command starts, so children inherit the job
    from birth (no assignment race) and are killed when the worker dies.
    Returns False when containment could not be established — callers must
    then refuse to run commands.

    POSIX has no portable equivalent: commands are killed on timeout/cancel via
    their process group, and a worker crash is reported as OUTCOME UNKNOWN.
    """
    global _JOB, _CONTAINED
    if _CONTAINED is not None:
        return _CONTAINED
    if platform.system() != "Windows":
        _CONTAINED = True
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in
                        ("ReadOp", "WriteOp", "OtherOp", "ReadTx", "WriteTx", "OtherTx")]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        job = k32.CreateJobObjectW(None, None)
        info = EXT()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = bool(job) and bool(
            k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        ) and bool(k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()))
        if ok:
            _JOB = job
        _CONTAINED = ok
    except Exception:  # noqa: BLE001
        _CONTAINED = False
    return bool(_CONTAINED)


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> str:
    """Drain ``stream`` keeping only the first and last ``limit/2`` bytes in memory."""
    half = max(1, limit // 2)
    head = bytearray()
    tail = bytearray()
    dropped = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if len(head) < half:
            take = half - len(head)
            head += chunk[:take]
            chunk = chunk[take:]
        if chunk:
            tail += chunk
            if len(tail) > half:
                dropped += len(tail) - half
                del tail[: len(tail) - half]
    text = head.decode("utf-8", "replace")
    if dropped:
        text += f"\n... [{dropped} bytes truncated] ...\n"
    return text + tail.decode("utf-8", "replace")


@activity.defn
async def dh_run_shell(req: ShellRequest) -> ShellResult:
    """Run one command; heartbeat every 5 s; kill the process tree on timeout/cancel."""
    from triforce.decision.shell_policy import child_env

    if problem := boundary_problem(req.boundary):
        return ShellResult(f"not run: {problem}", exit_code=-2)
    if not os.path.isdir(req.workdir):
        # Fail closed: never fall back to the worker's own directory.
        return ShellResult(f"not run: working directory does not exist: {req.workdir}",
                           exit_code=-2)
    if not workdir_allowed(req.workdir):
        return ShellResult("not run: working directory is outside the roots allowed on "
                           "this worker (DURABLEHAND_WORKDIRS)", exit_code=-2)
    if not ensure_containment():
        return ShellResult("not run: could not bind child processes to the worker's "
                           "lifetime (Job Object unavailable)", exit_code=-2)
    kwargs: dict[str, Any] = {}
    if platform.system() == "Windows":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    container = ""
    note = ""
    if sandbox_enabled():
        if not sandbox_workdir_ok(req.workdir):
            return ShellResult("not run: working directory path contains characters that "
                               "are not safe to mount (, = \" or a line break)", exit_code=-2)
        if sandbox_user_problem():
            return ShellResult(f"not run: {sandbox_user_problem()}", exit_code=-2)
        info = activity.info()
        container = sandbox_name(info.workflow_id, info.workflow_run_id)
        _, err = await sandbox_ensure(req.workdir, container)
        if err:
            return ShellResult(f"not run: {err}", exit_code=-2)
        argv = sandbox_exec_argv(req.command, container)
        # The docker client needs the host's own environment (pipe/socket, PATH);
        # none of it reaches the container.
        env: dict[str, str] | None = None
        note = ("\n[the sandbox container was reset: anything installed or changed "
                "outside /workspace is gone]")
    else:
        argv = shell_argv(req.command)
        env = child_env()

    def kill() -> None:
        # A process started by `docker exec` cannot be signalled from outside, so
        # a command that overruns takes its container with it; the next command
        # starts a fresh one.
        if container:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
        _kill_tree(proc.pid)

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=req.workdir,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
        **kwargs,
    )
    from triforce.durablehand.core import MAX_TOOL_OUTPUT_CHARS

    assert proc.stdout is not None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + req.timeout_s
    reader = asyncio.ensure_future(_read_bounded(proc.stdout, MAX_TOOL_OUTPUT_CHARS))
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                kill()
                text = await reader
                await proc.wait()
                return ShellResult(
                    truncate_middle(text + f"\n[timed out after {req.timeout_s}s; killed]" + note),
                    exit_code=-1, timed_out=True,
                )
            done, _ = await asyncio.wait({reader}, timeout=min(5.0, remaining))
            activity.heartbeat()
            if done:
                # EOF on the pipe is not process exit: a command can close its
                # output and keep running. The same deadline covers the wait.
                text = reader.result()
                while proc.returncode is None:
                    left = deadline - loop.time()
                    if left <= 0:
                        kill()
                        await proc.wait()
                        return ShellResult(
                            truncate_middle(
                                text + f"\n[timed out after {req.timeout_s}s; killed]" + note),
                            exit_code=-1, timed_out=True)
                    try:
                        await asyncio.wait_for(asyncio.shield(proc.wait()), min(5.0, left))
                    except asyncio.TimeoutError:
                        activity.heartbeat()
                return ShellResult(truncate_middle(text), exit_code=proc.returncode or 0)
    except asyncio.CancelledError:
        kill()
        raise


def _kill_tree(pid: int) -> None:
    try:
        if platform.system() == "Windows":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, check=False)
        else:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001 — best effort
        pass


ALL_ACTIVITIES = [dh_resolve_model, dh_judge_request, dh_llm_turn, dh_assess_shell,
                  dh_run_shell, dh_verify_approval, dh_sandbox_stop]
