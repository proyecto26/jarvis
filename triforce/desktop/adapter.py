"""agent-desktop adapter (vercel-labs/agent-desktop, envelope v2.x).

Drives the native executable directly (no shell, no npm shim) and returns the
JSON envelope ``{version, ok, command, data | error}``.

Safety model (from agent-desktop's decision-models guide):
- the model picks an *action name* and a *ref*; argv is built from a closed
  table here — model strings never become flags;
- refs must be ``@<snapshot_id>:eN`` and must come from this turn's candidates;
- free text (``set-value``) goes after ``--``;
- only ``disposition.delivery == "not_delivered"`` is safe to retry;
- ``--headed``, ``--force``, ``launch``, ``close-app``, ``press`` are not here:
  they need the Judge (follow-up).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

REF_RE = re.compile(r"^@[A-Za-z0-9]+:e\d+$")

#: action -> (subcommand, takes_ref, takes_text, read_only)
ALLOWED_ACTIONS: dict[str, tuple[str, bool, bool, bool]] = {
    "click": ("click", True, False, False),
    "set-value": ("set-value", True, True, False),
    "check": ("check", True, False, False),
    "uncheck": ("uncheck", True, False, False),
    "toggle": ("toggle", True, False, False),
    "expand": ("expand", True, False, False),
    "select": ("select", True, True, False),
    "scroll": ("scroll", True, False, False),
    "get": ("get", True, False, True),
    "is": ("is", True, False, True),
}

READ_ONLY_ACTIONS = frozenset(a for a, spec in ALLOWED_ACTIONS.items() if spec[3])


class DesktopError(RuntimeError):
    def __init__(self, code: str, message: str, envelope: dict | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.envelope = envelope or {}


@dataclass(frozen=True)
class Candidate:
    """A compact, value-free view of one actionable element."""

    ref: str
    role: str
    name: str
    states: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()

    def render(self) -> str:
        bits = [self.ref, self.role, repr(self.name)]
        if self.states:
            bits.append("[" + ",".join(self.states) + "]")
        if self.actions:
            bits.append("{" + ",".join(self.actions) + "}")
        return " ".join(bits)


def resolve_exe() -> str | None:
    env = os.getenv("AGENT_DESKTOP_EXE")
    if env and Path(env).is_file():
        return env
    appdata = os.getenv("APPDATA")
    if appdata:
        bindir = Path(appdata) / "npm" / "node_modules" / "agent-desktop" / "bin"
        for name in ("agent-desktop-win32-x64.exe", "agent-desktop-win32-arm64.exe"):
            if (bindir / name).is_file():
                return str(bindir / name)
    return shutil.which("agent-desktop")


def project_candidates(snapshot_data: Any, limit: int = 254) -> list[Candidate]:
    """Walk a snapshot tree and keep only nodes that carry a ref.

    Values are dropped on purpose (privacy + tokens). Accepts the envelope's
    ``data`` object; tolerant to ``tree``/``root``/``children`` layouts.
    """
    out: list[Candidate] = []

    def walk(node: Any) -> None:
        if len(out) >= limit:
            return
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        ref = node.get("ref")
        if isinstance(ref, str) and REF_RE.match(ref):
            out.append(
                Candidate(
                    ref=ref,
                    role=str(node.get("role", "")),
                    name=str(node.get("name", ""))[:120],
                    states=tuple(str(s) for s in node.get("states") or ()),
                    actions=tuple(str(a) for a in node.get("available_actions") or ()),
                )
            )
        for key in ("tree", "root", "children", "nodes"):
            if key in node:
                walk(node[key])

    walk(snapshot_data)
    return out


def build_action_argv(
    action: str,
    ref: str,
    allowed_refs: Iterable[str],
    text: str | None = None,
) -> list[str]:
    """Build argv for one action. Raises ValueError on anything off-table."""
    spec = ALLOWED_ACTIONS.get(action)
    if spec is None:
        raise ValueError(f"action {action!r} not allowed")
    sub, takes_ref, takes_text, _ = spec
    if takes_ref:
        if not REF_RE.match(ref or ""):
            raise ValueError(f"malformed ref {ref!r}")
        if ref not in set(allowed_refs):
            raise ValueError(f"ref {ref!r} was not offered this turn")
    argv = [sub]
    if takes_text:
        if text is None:
            raise ValueError(f"action {action!r} needs text")
        argv += ["--", ref, text]
    else:
        if text is not None:
            raise ValueError(f"action {action!r} takes no text")
        argv += ["--", ref]
    return argv


def is_retryable(envelope: dict) -> bool:
    """Only an action that was certainly not delivered may be blindly retried."""
    err = envelope.get("error") or {}
    disp = err.get("disposition") or (envelope.get("data") or {}).get("disposition") or {}
    return disp.get("delivery") == "not_delivered"


def delivered_verified(envelope: dict) -> bool:
    disp = (envelope.get("data") or {}).get("disposition") or {}
    return envelope.get("ok") is True and disp.get("delivery") == "delivered_verified"


Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess]


def _default_runner(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv), capture_output=True, text=True, encoding="utf-8",
        timeout=timeout, shell=False, check=False,
    )


class AgentDesktop:
    """Thin client. Every method returns the parsed envelope."""

    def __init__(self, exe: str | None = None, runner: Runner | None = None) -> None:
        self._exe = exe or resolve_exe()
        self._run = runner or _default_runner

    @property
    def available(self) -> bool:
        return bool(self._exe)

    def call(self, *argv: str, timeout: float = 30) -> dict:
        if not self._exe:
            raise DesktopError("NOT_INSTALLED", "agent-desktop executable not found")
        try:
            proc = self._run([self._exe, *argv], timeout)
        except subprocess.TimeoutExpired as exc:
            raise DesktopError("TIMEOUT", f"agent-desktop timed out after {timeout}s") from exc
        try:
            env = json.loads(proc.stdout or "")
        except ValueError as exc:
            raise DesktopError(
                "BAD_OUTPUT", (proc.stderr or proc.stdout or "")[:400]
            ) from exc
        if not isinstance(env, dict):
            raise DesktopError("BAD_OUTPUT", "envelope is not an object")
        return env

    def list_windows(self, app: str | None = None) -> dict:
        return self.call("list-windows", *(["--app", app] if app else []))

    def snapshot(self, window_id: str, root: str | None = None, max_depth: int = 10) -> dict:
        argv = ["snapshot", "--window-id", window_id, "-i", "--compact",
                "--max-depth", str(int(max_depth))]
        if root:
            if not REF_RE.match(root):
                raise ValueError(f"malformed root ref {root!r}")
            argv += ["--root", root]
        return self.call(*argv)

    def act(self, action: str, ref: str, allowed_refs: Iterable[str],
            text: str | None = None) -> dict:
        return self.call(*build_action_argv(action, ref, allowed_refs, text))
