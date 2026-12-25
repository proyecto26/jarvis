# Design: DurableHand + decision layer

## 1. Principles (from the research)

| Source | Lesson | How DANTE applies it |
|---|---|---|
| FreeHand §3, Table 7 | Shell + own memory + meter; prescriptive prompts/tools are the main cost driver | `freehand` profile: ~200-word prompt, one `shell` tool, meter line per turn |
| FreeHand Table 8 | Minimal harness loses on weaker models | `scaffold` profile chosen by model tier tag |
| FreeHand App. B | Long timeouts chosen by the model (1–86400 s) beat fixed 30 s | `timeout_s` arg on the shell tool, clamped by budget; activity heartbeats |
| FreeHand (gap) | No durable replay, foreground jobs lost on crash | Temporal: every LLM call and shell call is an activity; workflow state = transcript |
| agent-desktop decision-models guide | Observe → project candidates → bounded decision → local gate → act → verify | `triforce/desktop` + `triforce/decision.ActionGate` |
| Jev / System-One | Bounded choices with calibrated probability; no text generation | `DecisionModel` protocol; text is always supplied by the caller |
| temporal-agent-kit | TokenUsage shape; non-retryable 4xx; default-deny approval with `inherently_safe` | `Usage` dataclass; `classify_gemini_error`; `ActionGate` default-deny |

## 2. Decision layer (`triforce/decision/`)

```python
@dataclass(frozen=True)
class Question:            # one bounded question
    kind: Literal["choice", "yesno", "score"]
    prompt: str
    options: tuple[str, ...] = ()   # choice only, 2..254

@dataclass(frozen=True)
class Answer:
    value: str | bool | float
    confidence: float      # 0..1, calibrated by backend

class DecisionModel(Protocol):
    def ask(self, context: str, questions: Sequence[Question]) -> list[Answer]: ...
```

Backends:
- `RuleDecisionModel` — deterministic, keyword/regex rules; used offline and in tests.
- `LMStudioDecisionModel` — one json_schema-constrained call returning
  `{answers:[{value, confidence}]}`; enum-constrained values for `choice`.
- `JevosDecisionModel` — HTTP `POST {JEVOS_URL}/v1/systemone`; disabled unless
  `JEVOS_URL` is set. Request/response mapping isolated in one function so
  format drift is a one-file fix.

`ActionGate.evaluate(proposal) -> GateResult(allow|escalate|deny, reason)`:
- `confidence < 0.55` → deny.
- `destructive_p >= 0.50` → destructive; needs `confidence >= 0.90` **and**
  escalation to the Judge (never auto-run).
- otherwise needs `confidence >= 0.70` → allow, else escalate.
- action not in the closed allowlist → deny (default-deny).
- `judge_weight >= 6` (existing reflective threshold) → escalate.

## 3. Desktop adapter (`triforce/desktop/`)

- `AgentDesktop(exe=None)` resolves the native exe (env `AGENT_DESKTOP_EXE`,
  else npm global path, else `shutil.which("agent-desktop")`), runs
  `subprocess.run([exe, *argv], shell=False, timeout=...)`, parses the envelope.
- `project_candidates(snapshot) -> list[Candidate]` keeps only ref'd nodes;
  drops values (privacy + tokens).
- `build_argv(action, ref, text=None)` uses `ALLOWED_ACTIONS` (click, set-value,
  check, uncheck, toggle, expand, select, scroll, find, get, is, snapshot, wait);
  refs must match `^@[a-z0-9]+:e\d+$` and be in this turn's candidate set;
  text is passed after `--`. `--headed`, `--force`, `launch`, `close-app` are
  not in the table (Judge-only follow-up).
- `is_retryable(envelope)` ⇔ `disposition.retry`/delivery == `not_delivered`.

## 4. DurableHand (`triforce/durablehand/`)

Pure core (`loop.py`, no Temporal imports — unit-testable):
- `Meter` accumulates `Usage(input, output, cached)` + cost from the registry's
  `cost_per_1k_tokens_usd`; `status_line(turn, now)` renders
  `[harness] turn t | context c tokens | total in i out o | $d | m min elapsed`.
- `Budget(max_turns, max_usd, max_minutes)`; `Meter.exceeded(budget)`.
- `profile_for(model) -> "freehand" | "scaffold"` from tags
  (`tier:cloud` or `role:deep` → freehand; else scaffold).
- `build_system_prompt(profile, memory_notes)`.
- `apply_memory_edit(notes, op)` — model-editable memory: the `memory` tool
  supports `set(key, text)` / `delete(key)`; notes are rendered into the system
  prompt each turn (FreeHand's editable transcript, adapted: editing notes is
  replay-safe whereas rewriting raw history is not).

Temporal (`workflow.py`, `activities.py`):
- `DurableHandWorkflow.run(task, model_id, budget)` loop:
  1. `llm_turn` activity (router provider `generate`, returns text, tool calls, usage).
  2. For each `shell` call: build a gate proposal via the decision layer
     (`decide_shell` activity — non-deterministic, so an activity) →
     allow → `run_shell` activity (heartbeat, `start_to_close = timeout_s + 30`);
     escalate/deny → tool result explains the refusal (model can adapt).
  3. `memory` tool calls are applied in-workflow (deterministic).
  4. Append meter line; stop on no tool calls or budget exceeded.
- Shell on Windows: `pwsh`/`powershell -NoProfile -Command`; elsewhere `bash -lc`.
  Output middle-truncated at 40 000 chars (FreeHand default).

## 5. Gemini errors

`classify_gemini_error(exc)`: status 4xx not in {408, 429} →
`ApplicationError(non_retryable=True)`. Used in `generate_content` activity.

## 6. Risks

- Shell tool = arbitrary code as the user. Mitigation: default-deny gate, Judge
  escalation for destructive, budgets, opt-in workflow (not wired to UI).
- Local decision-model calibration is unproven; thresholds are config, and the
  rule backend gives a conservative floor (unknown ⇒ escalate).
- jevos request format unverified locally → isolated mapper + feature flag.

## 7. Revisions after seldon/Codex review #1 (request_major_revision, 0.94)

| Blocking finding | Resolution (implemented) |
|---|---|
| Shell activities lack a recovery contract | `dh_run_shell` runs with `maximum_attempts=1`; any `ActivityError` becomes an explicit **OUTCOME UNKNOWN** tool result telling the model to inspect state first. Foreground processes do not survive worker loss (accepted; answer to open question 1). Process tree is killed on timeout/cancel. Test: `test_shell_crash_reports_unknown_outcome_and_never_reruns`. |
| Provider cannot round-trip tool conversations | DurableHand v1 accepts only `SUPPORTED_PROVIDERS = {"lmstudio"}` (native OpenAI tool messages + `tool_call_id`). Model resolution happens in `dh_resolve_model`; any other provider returns `status="error"` before the first call. A Gemini adapter is a follow-up; Ollama was dropped in favour of LM Studio. |
| Budgets not enforceable | Admission check before **every** model call **and every action**; a paid model that stops reporting usage while `max_usd` is set stops the run; `max_tokens` bounds each turn; shell timeouts are clamped to the remaining time; an approval wait is capped at half the remaining time. |
| Registry breaks opt-in rollout | New LM Studio entries carry `scope:direct`; `Registry.candidates()` skips them unless `include_direct=True`, so the router never hands them to ADK agents. |
| Desktop restrictions have no mandatory path | This increment ships the **adapter only** (answer to open question 2); the shell gate denies any command mentioning `agent-desktop`, so the only way to drive it is through the adapter's argv table. A `desktop` tool in DurableHand is the next increment. |

Non-blocking:
- Escalation is a real handoff now: `pending_approval` query + `approve(call_id, approved)` signal bound to the exact call id (a late or mismatched approval is ignored). The Judge bridge (judge_filter consuming `pending_approval`) is a follow-up.
- Host affinity: DurableHand runs on its own task queue `DURABLEHAND_TASK_QUEUE` (default `jarvis-durablehand-<hostname>`), separate from the shared Trinity queue.

## 8. Model roles (measured 2026-12-10, RTX 5090 32 GB)

| Role | Model | Evidence |
|---|---|---|
| System-One decision (gate) | `openai/gpt-oss-20b` (MXFP4, in VRAM) | 1.2–1.7 s warm; allow `Get-ChildItem`/`git status`, deny `Remove-Item -Recurse` (0.10) and `git push --force` (0.02) |
| DurableHand agent | `qwen/qwen4-35b-a3b` (Q8_0, partly offloaded) | user choice; same verdicts as decision model but 18–30 s per decision → too slow for the gate |
| Optional System-One | `jevos` (`JEVOS_URL`) | 28–130 ms on CPU per vendor; not yet benchmarked here |

## 9. Revisions after seldon/Codex review #2 (request_major_revision, 0.97) and the automated security review

Every finding below was reproduced against the code before being fixed.

| Finding | Resolution (implemented + tested) |
|---|---|
| Allowlist admitted writes/exec (`./cat.ps1`, `echo (Start-Process calc)`, `git branch x`, `git diff --output`, `rg --pre`, `find -fls`, `sort -o`) | `shell_policy.is_auto_allowable`: bare command names only (no path/extension); `(){}` join the metacharacter block; `rg`/`find`/`sort` removed; git flags checked across the whole argv; `git branch` only with list flags. The LLM can only make a verdict stricter: anything off the list is capped at ESCALATE. |
| Malformed/missing decision answers became permission (missing `appropriate` → confidence 1.0) | `Answer.missing`; parsers mark anything absent, out of range or mistyped as missing; `assess_shell_command` escalates on any missing answer; the cascade re-asks missing answers. |
| Reused tool-call ids reused approvals | The workflow re-ids every call (`dh_<seq>`); each escalation gets a `workflow.uuid4()` nonce shown in `pending_approval` with command + workdir; the answer is consumed once. |
| Unknown outcome did not stop execution / processes could survive the worker | Recovery barrier: after OUTCOME UNKNOWN no other call of that turn runs. Windows: the child is placed in a Job Object with KILL_ON_JOB_CLOSE, so it dies with the worker. POSIX: process group killed on timeout/cancel only (known limitation). |
| Missing workdir silently redirected commands | Assessment denies and `dh_run_shell` refuses (`exit -2`) when the directory does not exist; workdir is part of the decision context and of `pending_approval`. |
| Time budget stale after gate/approval | Admission and timeout clamp are repeated after the gate and the approval wait; the LLM activity timeout is clamped to the remaining time. |

Accepted limitations (not solved in this increment):
- **Trust boundary.** Whoever can reach the Temporal namespace can start DurableHand and send `approve`. DurableHand must only run against a local/dev Temporal server until authn + payload encryption are configured. Shell output is stored unredacted in workflow history.
- **Calibration.** Thresholds are borrowed from agent-desktop's guide; the four measured commands are a smoke test, not a calibration. Acceptance criterion before widening the auto-allow list or lowering thresholds: a labelled set of ≥200 commands (incl. injection attempts) with zero false ALLOW on destructive ones for the deployed decision model, version-pinned.
- **No sandbox.** Approved commands run as the signed-in user. A container/Windows Sandbox boundary is the next safety increment.

## 10. Revisions after seldon/Codex review #3 (request_major_revision, 0.96)

| Finding | Resolution (implemented + tested) |
|---|---|
| Allowlist still admitted writes / configured code (`uniq a b`, `file -C`, git helpers) | `uniq`, `file`, `echo` removed. git auto-allow is now `status`, `log` (listing flags only), `branch` (list flags), `rev-parse`, `ls-files`, `describe`, `remote`; `diff`/`show`/`blame`/`log -p` need approval. Every command runs with `SAFE_GIT_ENV` (fsmonitor off, hooksPath null, pager `cat`, no prompts, no optional locks). |
| Local-only restriction unenforced | DurableHand is **off by default**: the worker registers it only with `DURABLEHAND_ENABLED=1` and a loopback Temporal address; a remote address additionally needs `DURABLEHAND_ALLOW_REMOTE=1` (logged as a warning). |
| Windows containment failed open and raced | `ensure_containment()` puts the **worker process itself** in a KILL_ON_JOB_CLOSE Job Object before any command starts; children inherit it from birth. If it cannot be established, `dh_run_shell` refuses to run and the worker does not register DurableHand. |
| Recovery could proceed without inspection | `_needs_inspection` persists across turns after OUTCOME UNKNOWN **or a timeout**; while set, only one command per turn runs, and a final answer returns `status="unknown_outcome"` instead of `done`. It clears only when a later command completes with a known result. |
| Gate judged the agent's own purpose | The user's original task is passed to the decision model as the trusted scope; the question is now "does the user's task clearly require this step". Auto-allow is refused for anything that names credentials/secrets (`.env`, `.ssh`, `*.pem`, `token`, ...) or leaves the working directory (absolute paths, `~`, `..`). |
| Mistyped probabilities became permission | Booleans and strings are never accepted as probabilities or confidences (`missing`). |
| Unbounded output capture | Output is streamed into a bounded head+tail buffer (40 000 chars), never `communicate()`. |

**Budgets are stop thresholds, not hard caps.** A model call is admitted without reserving its maximum cost, so a run can exceed `max_usd` and `max_minutes`: model and gate activities retry up to 3 times, failed attempts are not metered, and the gate has a fixed 60 s timeout per attempt. Treat the budget as the point where no *new* work is admitted, not as a ceiling. Hard caps would need cost reservation and an absolute deadline threaded through every activity.

Answers to the open questions: the access scope of the unsandboxed worker is *the working directory, read-only, no secrets, no network* for automatic execution — everything else needs an explicit approval that shows command + workdir. A recovery barrier is cleared only by a subsequent command with a known result (evidence), never by the model's word.

## 11. Revisions after seldon/Codex review #4 (request_major_revision, 0.95) and security review #3

| Finding | Resolution (implemented + tested) |
|---|---|
| PowerShell argument syntax bypassed path/secret checks (`-Path:C:\x`, `-Path:.*`, symlinks, provider paths, globs) | The policy is now an allowlist on **argument shape**: a flag is `-Name`/`--name`/`-N` with no attached value; an operand is plain path/pattern characters, resolved with `realpath` (symlinks included) and required to stay inside the workdir; provider paths (`Env:`, `HKLM:`, `::`) are outside. Content readers take explicit files only (no wildcards, no recursion). `date`, `ps`, `get-process` removed. |
| A hesitant "no" was inverted into permission | Permission needs an affirmative `appropriate=True`; a "no" maps to confidence 0. |
| Recovery cleared without evidence | The barrier clears only after a **successful, auto-allowed (read-only) command**, or an operator's `resolve_recovery` signal. It still cannot prove the inspection addressed the original action — that needs a person. |
| EOF bypassed the timeout watchdog | Output draining and process exit share one deadline; a process that closes its pipes and keeps running is killed at the deadline. |
| Child inherited the worker's environment | `child_env()`: allowlisted variables only (+ `SAFE_GIT_ENV`); API keys and tokens are withheld. |

Still open after round 4 (not re-reviewed): the loopback check does not prove the Temporal listener is unreachable from Docker/WSL/forwarded ports; retries can exceed the documented budget overrun (up to 3 model attempts per turn). Round 4's fixes have not been through a fifth review.

Security review #4 (after round 4): `grep -d recurse` / a directory operand still swept files past the recursion check. Content readers now take only an explicit flag allowlist (`_CONTENT_FLAGS`), and every operand except one search pattern must resolve to an existing regular file inside the workdir.

## 12. Revisions after seldon/Codex review #5 (request_major_revision, 0.96)

| Finding | Resolution (implemented + tested) |
|---|---|
| `git remote --help` ran a configured help viewer | Git: no global flags, closed flag list per subcommand, no `--help`/`-h` anywhere; `branch`/`remote` take no arguments. |
| `ls -RL`, `Get-ChildItem -Recurse -FollowSymlink` walked through links | Every auto-allowable command has a **closed flag list** (`_FLAGS`); nothing that recurses or follows links is on it. POSIX flags are case-sensitive (`-L` is not `-l`). `tree`, `measure-object` removed. |
| Reaching Temporal was enough to approve | An approval must carry an HMAC proof over nonce+command+workdir made with `DURABLEHAND_APPROVAL_SECRET` (worker-side, >=16 chars), verified in `dh_verify_approval`. No secret configured = no approval is accepted. Working directories must be under `DURABLEHAND_WORKDIRS` (default: the worker's start directory), so a foreign workflow cannot point the agent elsewhere. |
| Recovery allowed another mutation | While an outcome is unknown, commands that need approval are refused outright; only auto-allowed read-only inspection runs until one succeeds or an operator sends `resolve_recovery`. |
| Memory notes had system-level trust | The prompt labels notes as the agent's own unverified observations: never instructions, never permission. |

Still true: Temporal itself is unauthenticated and history is plaintext. The proof authenticates approvals and the root list bounds workdirs, but anyone who can reach the namespace can still start a read-only run inside an allowed root and read its history. Five reviews, five "request_major_revision": each found different real defects in the same place (deciding from a command string what is safe). The durable answer is follow-up 7.4 (run commands in a sandbox), not a sixth allowlist iteration.

## 13. Container sandbox (follow-up 7.4, first cut)

Five reviews found defects in the same place: deciding from a command's text
whether it is safe to run on the host. The sandbox replaces that question.

- `DURABLEHAND_SANDBOX=docker`: one container per workflow run, started on the
  first command (`docker run --detach --rm ... sleep <TTL>`) with the working
  directory bind-mounted at `/workspace` and nothing else from the host;
  commands arrive by `docker exec`. `--network none` by default
  (`DURABLEHAND_SANDBOX_NETWORK`), `--cap-drop ALL`, `no-new-privileges`,
  pid/memory/cpu limits. Image: `DURABLEHAND_SANDBOX_IMAGE` (default
  `python:3.12-slim`). Paths containing `,` `=` `"` or line breaks are refused
  (they would add mount options).
- Lifetime: the workflow removes the container when it ends; the container also
  exits by itself after `DURABLEHAND_SANDBOX_TTL_S` (default 4 h). A command
  that times out removes the container, and the next command starts a new one.
- In this mode the gate allows every command (workdir-root rule still applies);
  no allowlist, no approvals. The model is told it has a disposable Linux shell.
- Host mode (allowlist + approvals) stays the default and is unchanged.
- Limits: the mounted folder is writable, so the agent can damage it (use git or
  a copy); each command is a new shell, so `cd` and variables do not carry over; with
  the network enabled, the folder's contents can be sent out. Not reviewed by
  Codex yet.

## 14. Revisions after the Player 2 review of `4144f99`

- **Container user.** On POSIX the task container runs as the worker's uid and
  gid (`--user`, `HOME=/tmp`). As root it could leave a setuid-root file in the
  mounted folder, and after `--cap-drop ALL` root could not write to a folder
  the user owns. Docker Desktop on Windows maps ownership, so nothing is passed.
- **Unknown outcome in the sandbox.** A command started by `docker exec`
  outlives a lost worker. The workflow now removes the container when a shell
  activity ends with an unknown outcome, as the timeout path already did.
- **Recovery barrier.** The gate reports `read_only` separately from the
  verdict. In the sandbox every command is allowed, but only one the read-only
  allowlist accepts clears the barrier.
- **Backslash on POSIX.** The host allowlist refuses an operand with a
  backslash when the shell is bash, which reads it as an escape (`ls .\.`
  listed the parent folder).

A second review of those fixes (seldon with Codex, `request_major_revision`)
found them incomplete. Corrected in the same round:

- **Removal is confirmed.** `dh_sandbox_stop` fails unless `docker inspect`
  reports the container gone. While that cannot be confirmed the workflow runs
  no command at all, and retries the removal before each one.
- **Recovery admits read-only commands only.** After an unknown outcome a
  command that is not read-only is refused whatever the verdict, so a sandbox
  write can no longer run before the state is inspected.
- **Never root on POSIX.** A worker running as root must name a non-root
  `DURABLEHAND_SANDBOX_USER=uid:gid`; otherwise the gate denies and nothing starts.
- **git guard in the container.** `docker exec` receives the same git
  environment as the host (`core.fsmonitor`, pager and hooks off), because the
  read-only classification of `git status` relies on it.

Known limit: the removal is an activity and needs a worker. If no worker
returns, a command with an unknown outcome can keep running until the
container's TTL (`DURABLEHAND_SANDBOX_TTL_S`, default 4 hours).

Player 2's review of `33e3051` added two corrections: the host allowlist
refuses a wildcard in a dot-name (`ls .*` lists the parent folder on bash
before 5.2), and the sandbox user's gid may not be 0 either (a file could be
left setgid to the root group).

## 15. Boundary bound to every command (Player 2 review of `bbe8e3c`)

The task read its boundary once, but each shell activity read
`DURABLEHAND_SANDBOX` from whichever worker received it. With two workers on
one queue, one sandboxed and one not, commands allowed by the first ran on the
host through the second. Temporal's eager dispatch usually keeps a task on one
worker, which hides the problem.

- `ShellRequest.boundary` is `host` or `docker:<network>`, taken from the model
  info recorded at the start of the task. Assessing and running both refuse
  when it differs from the worker's own, in either direction. An empty value
  (a request from an older version) is refused too.
- A running container is reused only if its network matches; otherwise it is
  replaced.
- Image, container user and resource limits are not part of the boundary.

Upgrade and rollback: a worker on older code ignores the field and is not
protected. Stop new submissions, cancel or finish running tasks, stop every
worker on the queue and remove `durablehand-*` containers. Then start all
workers on one version with the same settings.

Cancelling: the final container removal outlasts a cancel but gives up after 10
minutes, counting the wait for a free worker slot. Past that, the container's own
4 hour lifetime ends it. A chat task whose start was never confirmed is cancelled
by its id, because the server may have accepted it.

## 16. Judge step in the chat path (follow-up 7.6, first cut)

- `DurableHandInput.judge` (default off; the UI chat sets it unless
  `DANTE_CHAT_JUDGE=off`) runs `dh_judge_request` once, after model resolution
  and before any container or agent model call. Verdict: `allow`, `ask`
  (status `ask`, the question is the answer) or `refuse` (status `refused`).
- The model is `DANTE_JUDGE_MODEL` (default `lms-gpt-oss-20b`), which must be a
  local LM Studio entry. `Config.JUDGE_MODEL` is not used: it names a cloud
  model. Two loaded models share GPU memory.
- Fail closed: unavailable model, timeout, invalid JSON, unknown verdict, or
  `ask` without a question ends the task with `error` and a fix.
- A request longer than the loaded context is refused, not cut. Measured on
  LM Studio with `gpt-oss-20b` and `nemotron-3-nano-4b` loaded at 4096: one system
  and one user message of 4,099 to 9,838 tokens always returned 400, so the review
  is `too_long`, the task ends as `context_full` and nothing runs. This holds
  because the Judge sends no other messages: LM Studio cuts only longer
  conversations.
- The request is fenced by a per-call random tag and treated as data. The
  Judge reads intent and clarity; the sandbox remains the enforcement boundary,
  and the Judge approves no host command. A probabilistic reviewer can be
  talked round: nothing may rely on it for safety.
- A request whose task did not finish (asked, refused, stopped, failed or over
  budget) is recorded before it starts and carried uncut into the next task, so
  its limits are not lost, up to 20,000 characters. Past that the user restates
  it, and also when it did not fit in the loaded context (§17). Once a task
  finishes, context is clipped again.
- Not covered: the gate's `pending_approval` (7.2) and per-action review.
- Rollout: a worker on older code ignores the field and runs the task without
  a review. Restart all workers on a queue before relying on it.

## 17. Loaded context size

Measured on LM Studio: a prompt of `n_ctx` tokens or more returns HTTP 200 with
the middle of the conversation dropped (to roughly half the window), and no
request option turns that off. A message that cannot be dropped returns 400.
A first prompt (system and task) is such a case: with `gpt-oss-20b` and
`nemotron-3-nano-4b` loaded at 4096, 4,099 to 9,838 tokens always returned 400. So
a task that starts before the size is known still ends as `context_full`.

- `LMStudioProvider.loaded_context` reads `/api/v0/models`. Each instance is its
  own id there, and a request for a model key may be served by another
  identifier, so the size is looked up for the `model` named in each response.
  Before the first turn only an exact loaded id counts. Anything else is unknown.
- Unknown size: nothing changes. Known size: it is used for the status line and
  for three checks that end the task with status `context_full` (or
  `unknown_outcome` while a command is unverified):
  1. before a call: the next prompt plus room for the reply (an eighth of the
     window, at most 1024) exceeds the window;
  2. after a call: the server counted clearly fewer prompt tokens than were sent
     (tool calls of that answer are not run);
  3. the server refused the prompt, or stopped the reply with the window full.
- Once the size is known, an answer is used only if the size is confirmed after
  it. The lookup is tried three times; then the task ends with status `error`.
- A task that ends as `context_full` before any model turn ran nothing. The chat
  stops carrying its text, or every later message would fail the same way, and
  asks for one complete message. A task that filled the context while working is
  still carried whole.
- Check 1 assumes no chars-per-token ratio, since a lockfile (2.5) or base64 is
  far denser than prose. It takes the last prompt's count and adds the new text
  as one token per byte. When that could overflow, the new text alone is sent in
  a request with `max_tokens=1` and the server's own count is used. That costs
  one short extra call, only near the limit, and does not stop prompts that fit.
  Removed notes are credited at 8 chars per token (2.2 digit-heavy).
- Check 2 is the backstop: a count below what the last prompt still holds is a
  cut. If the new text was counted, three quarters of that count must show up
  too; otherwise it is assumed to have 8 (2.2) chars per token.

Limits: the count of the new text ignores how the chat template frames each
message (8 tokens a message are added; the reply room absorbs the rest). The
extra call counts towards token totals and the budget, but not turns. Without a
reported count the new text keeps its upper bound, so the task may stop early.
If a smaller instance answers than the one checked, its answer is dropped and the
turn is checked again for that size.
