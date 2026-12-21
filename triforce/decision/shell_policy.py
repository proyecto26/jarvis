"""Allowlist ceiling for automatic shell execution.

Only a *single, read-only* command may run without approval. This is a ceiling,
not a guarantee of safety: the decision model must also approve, and anything
not matched here escalates to a human/the Judge.

Extend per machine with ``DURABLEHAND_SAFE_COMMANDS`` (comma-separated binary
names, lower-case). Only add commands that cannot write, delete, execute code
or reach the network.
"""

from __future__ import annotations

import os
import platform
import re
import shlex

#: Read-only binaries / cmdlets (lower-case bare names).
#: Excluded on purpose (need approval): rg (--pre runs a command), find
#: (-exec/-fls), sort (-o), uniq (second operand is an output file), file
#: (-C compiles a magic database), echo (pointless and a quoting hazard).
SAFE_BINARIES: frozenset[str] = frozenset({
    "ls", "dir", "pwd", "cat", "head", "tail", "wc", "grep",
    "stat", "du", "df", "which", "whoami",
    # PowerShell cmdlets
    "get-childitem", "gci", "get-content", "gc", "get-item", "gi", "get-location",
    "select-string", "sls", "test-path", "resolve-path",
    "get-date", "get-command", "get-filehash",
})

#: git subcommands that only read AND do not run diff/textconv drivers.
#: ``diff``/``show``/``blame``/``log -p`` can invoke helpers configured in the
#: repository, so they need approval. ``status`` runs with fsmonitor disabled
#: (see ``SAFE_GIT_ENV``).
SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "log", "branch", "rev-parse", "ls-files", "describe", "remote",
})
_GIT_LOG_FLAG_RE = re.compile(
    r"^(--oneline|--graph|--decorate|--all|--no-color|-n|-\d+|--max-count=\d+|"
    r"--since=[\w .:-]+|--until=[\w .:-]+|--author=[\w .@-]+|--format=%[\w %:-]+|"
    r"--pretty=(oneline|short|medium|full)|--abbrev-commit|--reverse|--no-merges|--merges)$"
)

#: Environment applied to every DurableHand shell command: neutralises
#: repository-configured executables for the auto-allowed git subcommands.
SAFE_GIT_ENV: dict[str, str] = {
    "GIT_CONFIG_COUNT": "3",
    "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "core.pager", "GIT_CONFIG_VALUE_1": "cat",
    "GIT_CONFIG_KEY_2": "core.hooksPath", "GIT_CONFIG_VALUE_2": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}

#: Reading these would put secrets into model context and workflow history.
_SENSITIVE_RE = re.compile(
    r"(^|[\\/\s\"'=:])(\.env\b|\.ssh\b|\.aws\b|\.gnupg\b|\.npmrc\b|\.netrc\b|"
    r"\.git-credentials\b|id_(rsa|dsa|ecdsa|ed25519)\b)|credential|secret|password|"
    r"passwd|token|apikey|api_key|\.(pem|key|pfx|p12|kdbx)\b|shadow\b",
    re.IGNORECASE,
)
#: ``C:\\x``, ``C:x`` (drive-relative), ``/x`` and ``\\x`` all leave the relative tree.
_ABS_RE = re.compile(r"^([A-Za-z]:|[\\/])")


#: An argument must look like one of these or the command needs approval.
#: Flags carry no attached value: PowerShell's ``-Path:C:\\x`` and ``--opt=value``
#: would smuggle an operand past the path checks.
_FLAG_RE = re.compile(r"^--?[A-Za-z][A-Za-z0-9-]*$|^-\d+$")
#: Operands: plain path/pattern characters only (optional single-letter drive).
_OPERAND_RE = re.compile(r"^([A-Za-z]:)?[A-Za-z0-9_.\-\\/* ]+$")


def _resolved(token: str, workdir: str) -> str | None:
    """Canonical path of an operand (symlinks resolved), or None if unresolvable."""
    if not workdir:
        return None
    try:
        base = os.path.realpath(workdir)
        literal = re.split(r"[*]", token, 1)[0]  # resolve the part before a wildcard
        target = literal if _ABS_RE.match(literal) else os.path.join(base, literal)
        return os.path.realpath(target)
    except (ValueError, OSError):
        return None


def _posix_shell() -> bool:
    """The host shell is bash everywhere but Windows (see ``shell_argv``)."""
    return platform.system() != "Windows"


def _operand_problem(token: str, workdir: str) -> str | None:
    if "\\" in token and _posix_shell():
        # bash reads a backslash as an escape, not a separator: ``ls .\.`` lists
        # the parent folder while the path checks below see ``.``.
        return "has a backslash, which bash treats as an escape"
    if not _OPERAND_RE.match(token):
        return f"argument {token!r} has characters outside the plain path/pattern set"
    if any(part.startswith(".") and "*" in part for part in re.split(r"[\\/]", token)):
        # Before bash 5.2 (macOS ships 3.2) ``.*`` also matches ``.`` and ``..``,
        # so ``ls .*`` lists the parent folder.
        return "has a wildcard in a dot-name, which older bash expands to the parent folder"
    if _escapes_workdir(token, workdir):
        return "references a path outside the working directory"
    real = _resolved(token, workdir)
    if real is not None:
        base = os.path.realpath(workdir)
        try:
            inside = os.path.commonpath([base, real]) == base
        except ValueError:
            inside = False
        if not inside:
            return "resolves (through a link) outside the working directory"
        if _SENSITIVE_RE.search(real[len(base):]):
            return "may read credentials or secrets"
    return None


def _escapes_workdir(token: str, workdir: str) -> bool:
    """True when a path-like argument points outside ``workdir``.

    Relative paths without ``..`` stay inside. Absolute paths and ``..`` are
    resolved and must remain under ``workdir``; with no known workdir they are
    treated as outside. ``~`` and UNC paths always count as outside.
    """
    val = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token
    if val.startswith("~") or val.startswith("\\\\"):
        return True
    # PowerShell provider paths (Env:, HKLM:, Cert:, Registry::, FileSystem::C:\...)
    # reach outside the file tree; only a single-letter drive is a file path.
    if "::" in val or re.match(r"^[A-Za-z][A-Za-z0-9]+:", val):
        return True
    is_abs = bool(_ABS_RE.match(val))
    if not is_abs and ".." not in re.split(r"[\\/]", val):
        return False
    if not workdir:
        return True
    try:
        base = os.path.realpath(workdir)
        target = os.path.realpath(val if is_abs else os.path.join(base, val))
        return os.path.commonpath([base, target]) != base
    except (ValueError, OSError):
        return True


#: Shell metacharacters that chain, redirect, substitute or background.
#: Parentheses/braces are PowerShell subexpressions and script blocks:
#: ``echo (Start-Process calc)`` runs the nested command.
_META_RE = re.compile(r"[;&|`$<>(){}\n\r]")
_BARE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")

#: Flag prefixes that turn otherwise read-only tools into writers/executors.
_UNSAFE_FLAG_PREFIXES: tuple[str, ...] = (
    "-exec", "-ok", "-delete", "-fprint", "-fls", "--output", "--pre", "--compress",
    "-outfile", "-filepath",  # PowerShell Out-File-ish parameters
)
_UNSAFE_GIT_PREFIXES: tuple[str, ...] = (
    "--output", "--ext-diff", "--textconv", "--config-env", "-c", "-C", "--exec-path",
    "--git-dir", "--work-tree", "--upload-pack", "--receive-pack",
)
_GIT_BRANCH_LIST_FLAGS = frozenset({
    "--list", "-l", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
    "--show-current", "--contains", "--merged", "--no-merged", "--no-color", "--color",
})


#: Commands that print file *contents*. They must name explicit files: a glob or a
#: recursive walk could sweep a secret file into model context.
CONTENT_READERS: frozenset[str] = frozenset({
    "cat", "head", "tail", "grep", "wc", "get-content", "gc", "select-string", "sls",
    "get-filehash",
})
_GLOB_RE = re.compile(r"[*?\[\]]")
_PATTERN_READERS = frozenset({"grep", "select-string", "sls"})
#: The only flags a content reader may take (lower-case).
_CONTENT_FLAGS: frozenset[str] = frozenset({
    "-n", "-i", "-c", "-l", "-w", "-v", "-h", "--count", "--ignore-case",
    "--line-number", "-path", "-pattern", "-totalcount", "-tail", "-head", "-first", "-last",
    "-simplematch", "-casesensitive", "-raw", "-encoding", "-algorithm", "--lines", "--bytes",
})
_RECURSE_FLAG_RE = re.compile(r"^(-[A-Za-z]*[rR][A-Za-z]*|--recursive|--dereference-recursive|"
                              r"-recurse|-include|-exclude)$", re.IGNORECASE)

#: Environment variables a child command may inherit. Everything else (API keys,
#: tokens, cloud credentials living in the worker's environment) is withheld.
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USER", "LOGNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PSMODULEPATH", "LANG", "LC_ALL", "TERM", "SHELL", "TZ", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
)


def child_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for DurableHand shell commands (+ ``SAFE_GIT_ENV``)."""
    src = os.environ if environ is None else environ
    upper = {k.upper(): (k, v) for k, v in src.items()}
    env = {upper[name][0]: upper[name][1] for name in ENV_ALLOWLIST if name in upper}
    env.update(SAFE_GIT_ENV)
    return env


def _extra_binaries() -> frozenset[str]:
    raw = os.getenv("DURABLEHAND_SAFE_COMMANDS", "")
    return frozenset(x.strip().lower() for x in raw.split(",") if x.strip())


def _binary_name(token: str) -> str | None:
    """Only a bare command name resolves: ``./cat.ps1`` or ``C:\\x\\git.exe`` would
    let a local script or an arbitrary path masquerade as a trusted tool."""
    return token.lower() if _BARE_NAME_RE.match(token) else None


#: Closed flag list per auto-allowable command (lower-case). A flag that is not
#: listed needs approval — in particular anything that recurses or follows links
#: (``ls -R``/``-L``, ``Get-ChildItem -Recurse``/``-FollowSymlink``), because the
#: path checks only see the operands that were typed, not what a walk visits.
_FLAGS: dict[str, frozenset[str]] = {
    "ls": frozenset({"-l", "-a", "-la", "-al", "-1", "-h", "-lh", "-lah", "-alh"}),
    "dir": frozenset(), "pwd": frozenset(), "whoami": frozenset(),
    "which": frozenset(), "stat": frozenset(),
    "du": frozenset({"-h", "-s", "-sh"}), "df": frozenset({"-h"}),
    "get-childitem": frozenset({"-path", "-filter", "-name", "-file", "-directory", "-force"}),
    "gci": frozenset({"-path", "-filter", "-name", "-file", "-directory", "-force"}),
    "get-item": frozenset({"-path"}), "gi": frozenset({"-path"}),
    "get-location": frozenset(), "get-date": frozenset(),
    "test-path": frozenset({"-path"}), "resolve-path": frozenset({"-path"}),
    "get-command": frozenset({"-name"}),
}
_GIT_FLAGS: dict[str, frozenset[str]] = {
    "status": frozenset({"-s", "--short", "-b", "--branch", "--porcelain"}),
    "rev-parse": frozenset({"--show-toplevel", "--abbrev-ref", "--short"}),
    "ls-files": frozenset({"--others", "--modified", "--cached"}),
    "describe": frozenset({"--tags", "--always"}),
    "remote": frozenset({"-v", "--verbose"}),
    "branch": _GIT_BRANCH_LIST_FLAGS - {"--contains", "--merged", "--no-merged"},
}


_POWERSHELL_NAMES = frozenset({
    "get-childitem", "gci", "get-content", "gc", "get-item", "gi", "get-location",
    "select-string", "sls", "test-path", "resolve-path", "get-date", "get-command",
    "get-filehash",
})


def _git_allowable(args: list[str], workdir: str) -> tuple[bool, str]:
    # No global flags (``git -c ...``, ``--exec-path``, ``--help``): the
    # subcommand must come first. ``--help``/``-h`` anywhere dispatches to a
    # configurable help viewer, so they are never on a closed list.
    if not args or args[0].startswith("-"):
        return False, "git global flags are not auto-allowed"
    sub, rest = args[0], args[1:]
    if sub not in SAFE_GIT_SUBCOMMANDS:
        return False, f"git {sub} is not a read-only subcommand"
    if sub == "log":
        if any(not _GIT_LOG_FLAG_RE.match(t) for t in rest):
            return False, "git log is only auto-allowed with listing flags (no patches/paths)"
        return True, ""
    allowed = _GIT_FLAGS[sub]
    for t in rest:
        if t.startswith("-"):
            if t not in allowed:
                return False, f"git {sub} flag {t!r} is not on the allowlist"
        elif sub in ("branch", "remote"):
            return False, f"git {sub} with an argument can modify the repository"
        else:
            problem = _operand_problem(t, workdir)
            if problem:
                return False, problem
    return True, ""


def is_auto_allowable(command: str, workdir: str = "") -> tuple[bool, str]:
    """Return (True, "") when ``command`` may run without approval."""
    cmd = (command or "").strip()
    if not cmd:
        return False, "empty command"
    if _META_RE.search(cmd):
        return False, "contains shell chaining/redirection/substitution characters"
    try:
        # Keep backslashes literal: POSIX shlex would eat them and turn
        # ``C:\\Windows\\x`` into ``C:Windowsx`` (which looks relative).
        tokens = shlex.split(cmd.replace("\\", "\\\\"), posix=True)
    except ValueError:
        return False, "cannot be parsed"
    if not tokens:
        return False, "empty command"
    binary = _binary_name(tokens[0])
    if binary is None:
        return False, "command must be a bare name (no path or extension)"
    args = tokens[1:]
    if _SENSITIVE_RE.search(cmd[len(tokens[0]):]):
        return False, "may read credentials or secrets"
    if any(_escapes_workdir(t, workdir) for t in args):
        return False, "references a path outside the working directory"
    if binary == "git":
        return _git_allowable(args, workdir)
    if binary not in SAFE_BINARIES | _extra_binaries():
        return False, f"{binary!r} is not on the read-only allowlist"
    allowed_flags = _CONTENT_FLAGS if binary in CONTENT_READERS else _FLAGS.get(binary, frozenset())
    for t in args:
        if t.startswith("-"):
            # PowerShell parameters are case-insensitive; POSIX flags are not
            # (``ls -L`` follows links, ``ls -l`` does not).
            flag = t.lower() if binary in _POWERSHELL_NAMES else t
            if flag not in allowed_flags and not (
                binary in CONTENT_READERS and re.match(r"^-\d+$", t)
            ):
                return False, f"flag {t!r} is not on the allowlist for {binary}"
            continue
        problem = _operand_problem(t, workdir)
        if problem:
            return False, problem
    if binary in CONTENT_READERS:
        if any(_GLOB_RE.search(t) for t in args):
            return False, "content readers must name explicit files (no wildcards)"
        # Every operand must be an existing regular file, so a directory can never
        # be swept. Pattern-taking readers get exactly one non-file operand.
        operands = [t for t in args if not t.startswith("-")]
        non_files = []
        for t in operands:
            real = _resolved(t, workdir)
            if real is None or not os.path.isfile(real):
                non_files.append(t)
                if real is not None and os.path.isdir(real):
                    return False, "content readers cannot take a directory"
        allowed_non_files = 1 if binary in _PATTERN_READERS else 0
        # numeric operands (head -n 5 / -TotalCount 5) are values, not paths
        non_files = [t for t in non_files if not t.isdigit()]
        if len(non_files) > allowed_non_files or not (len(operands) - len(non_files)):
            return False, "content readers must name existing files inside the working directory"
    return True, ""
