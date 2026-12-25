# triforce/server — DANTE UI WebSocket server

FastAPI server exposing the Executor to the UI over a single WebSocket at
`ws://127.0.0.1:8420/ws` (health: `GET http://127.0.0.1:8420/healthz`,
alias `/health`). The wire protocol is defined in
[`ui/ARCHITECTURE.md`](../../ui/ARCHITECTURE.md) §2 and mirrored in
`ui/web/src/protocol.ts` (client) and `triforce/server/protocol.py` (server).

## Install (deliberately NOT in pyproject.toml)

Server dependencies are installed manually so the core `triforce` package
stays dependency-light:

```sh
pip install fastapi "uvicorn[standard]" websockets
# optional, for the selftest's WebSocket TestClient:
pip install httpx
```

## Run

```sh
uvicorn triforce.server.app:app --host 127.0.0.1 --port 8420
# or equivalently:
python -m triforce.server   # binds 127.0.0.1:8420 (loopback only)
```

## Selftest

```sh
python -m triforce.server.selftest
```

Runs protocol smoke assertions (handshake, chat streaming, cancel, malformed
frames, disconnect mid-stream, sequential connections) against the simulated
Executor via fastapi's TestClient; exits 0 with a skip message if fastapi or
httpx is missing. The import-guard check (module imports without fastapi)
always runs.

## Protocol summary (v1)

Every JSON frame carries `v: 1` and `type`. Unknown types, unknown fields,
and frames with `v` above 1 are logged and dropped; malformed frames get an
`error` with code `bad_message`.

Client → server: `client.hello {client}`, `chat.send {id, text}`,
`chat.cancel {id}`, `ping`.

Server → client, per connection:

1. `server.hello {protocol: 1, simulated}` — `simulated: true` means the
   demo responder is answering (see below).
2. `agent.state {state}` and `system.mode {mode}` snapshots, then again on
   every change.
3. Per `chat.send`: `agent.state` walks `listening → thinking → speaking`,
   `chat.delta {id, text}` streams the reply, `chat.complete {id}` ends it
   (also after `chat.cancel`, possibly after a final partial delta), then
   `agent.state: idle` when no exchange is in flight.
4. `error {code, message, id?}` — `bad_message`, `executor_unavailable`,
   `internal`; when `id` is present that exchange is over (treat as
   `chat.complete`).
5. `pong` answers `ping`.

Connections are stateless: no resume or replay after reconnect.

## Allowed origins

Any page in a browser on this machine can try to open the WebSocket, and
browsers do not block that: the server refuses the handshake (HTTP 403) unless
the `Origin` is known. Defaults: `http://127.0.0.1:5173`, `http://localhost:5173`
(Vite dev), the same hosts on `:4173` (preview), and `file://` for the packaged
desktop shell. A client that sends no `Origin` (a script, the selftest) is
accepted. `DANTE_UI_ALLOWED_ORIGINS` (comma-separated) replaces the list.

`file://` is also the origin of any HTML file opened from disk, so it is left
out by default when `DANTE_CHAT_BACKEND=durablehand`: the packaged desktop app
then falls back to its demo persona unless you add `file://` to
`DANTE_UI_ALLOWED_ORIGINS`. A refused origin looks like "server unreachable" in
the UI; the server log names the origin it refused.

## DurableHand task path (opt-in)

With `DANTE_CHAT_BACKEND=durablehand`, each `chat.send` starts one
`DurableHandWorkflow` and the reply streams its progress lines (`› $ command
-> exit 0`) followed by the answer and the harness meter line.

Server environment:

- `DANTE_CHAT_MODEL` — model id from `triforce/llm/models.yaml` (required).
- `DANTE_CHAT_WORKDIR` — absolute folder the agent works in (required).
- `DANTE_CHAT_MAX_TURNS` (default 30), `DANTE_CHAT_MAX_MINUTES` (default 20).
- `DANTE_CHAT_JUDGE` — `off` skips the Judge's review (on by default).

It needs a Temporal server and a worker on the same machine started with
`DURABLEHAND_ENABLED=1`, `DURABLEHAND_SANDBOX=docker` and the same folder in
`DURABLEHAND_WORKDIRS`.

### The Judge step

Before a container starts or the agent's first model call, a local model reviews
the request once (with the context the task carries) and answers:

- `allow` — the task runs. Ordinary work in the folder, including editing and
  deleting files there on request, is allowed.
- `ask` — nothing runs; the reply is one question. Answer it in your next
  message: requests whose task did not finish ride along in full, with their
  limits.
  If they exceed 20,000 characters, you are asked to send one complete message.
- `refuse` — nothing runs; the reply says why (only for clear harm).

If the review cannot be done (model or server unavailable, timeout after 120 s,
invalid reply, not a local model), nothing runs and the reply says how to fix
it. The verdict shows in the progress lines. The Judge checks intent and clarity
only: it is a model and can be wrong, the Docker sandbox is what enforces limits.

The model is set on the **worker**: `DANTE_JUDGE_MODEL`, a registry id of a
local LM Studio model (default `lms-gpt-oss-20b`, about 12 GB). "Local" is the
registry's flag: the request goes to whatever `LMSTUDIO_BASE_URL` names, so
keep that on a machine you trust. If it differs
from `DANTE_CHAT_MODEL`, LM Studio holds both, and they share GPU memory: a
pair that does not fit is offloaded to system RAM, swapped or fails to load.
Use the same id for both, or a small Judge model, on a tight GPU. Restart
workers together: an older worker ignores the review request and runs the task.

The chat has no approval flow, so these
tasks are started with `require_sandbox`: a worker that is not in sandbox mode
refuses the task and runs nothing. Every command also carries the boundary the
task started with, and a worker with other `DURABLEHAND_SANDBOX` or
`DURABLEHAND_SANDBOX_NETWORK` settings refuses it. Give all workers on a queue
the same settings. The folder is mounted writable, so point it
at a git repository or a copy. `chat.cancel` and a dropped connection cancel
the task. Each message is a new task; the last three exchanges of the
connection ride along as context, cut to 1,500 characters each once their task
has run. `DANTE_FORCE_SIMULATED=1` still wins.

## Changing a model: `/model`

With `DANTE_ROUTER=on`, a chat message that starts with `/model` is answered by
the server and never reaches an agent:

- `/model` lists every agent, its model, where that comes from, and whether its
  provider can serve it.
- `/model <agent>` shows one agent and the models it may use.
- `/model <agent> <model-id>` sets and saves the model. `all` sets every agent.
- `/model <agent> <model-id> --session` sets it until this server stops.
- `/model <agent> default` goes back to `triforce/llm/agents.yaml`.

A session choice outranks a saved one, and both outrank `agents.yaml`. Saving a
model drops that agent's session choice. Saved choices live in
`memory/model_pins.json`, which git ignores.

The Executor follows a change from the next message on every connection. The
other agents do not run in this server: other processes read saved choices when
they build them, and the dream cycle each time it starts. If the chosen model cannot be served, the agent uses its
fallback until it can (provider checks are cached for 30 seconds). An agent with
no cloud model in `agents.yaml` refuses one here too.

`chat_judge` is listed read-only, and DurableHand tasks keep `DANTE_CHAT_MODEL`.

With an LM Studio model the meter shows the context size the model is loaded
with, and a task that no longer fits ends with `[context_full]` and how to raise
it. LM Studio would otherwise drop the middle of the conversation and answer
anyway. Near the limit, one extra one-token request counts the new text.
There is no history compaction. If a message does not fit at all, nothing runs
and the chat starts over from the next message.

## Real Executor vs simulated

At connection time the server picks a responder (`triforce/server/executor.py`):

- **Real path** — activates when `google-adk` is importable AND either Gemini
  credentials are configured (`GOOGLE_API_KEY` or `GEMINI_API_KEY` env/.env,
  or `GOOGLE_GENAI_USE_VERTEXAI=true`) or `DANTE_ROUTER=on` put the Executor on
  LM Studio (see `triforce/llm/agents.yaml`). The connection gets its own ADK
  `InMemoryRunner` session driving `triforce.agents.executor.agent
  .executor_agent`, with SSE token streaming when the ADK version supports it.
  `server.hello` carries `simulated: false`.
  On LM Studio a chat that no longer fits in the loaded context ends with an
  error that says so. Reload the page to start a new one.
- **Simulated path** — anything else (or `DANTE_FORCE_SIMULATED=1`): the
  `DemoResponder` streams a canned-but-varied reply token by token with
  realistic delays and identical protocol behavior. `server.hello` carries
  `simulated: true`. `DANTE_DEMO_TIME_SCALE` (float, default `1.0`) scales
  the demo delays — the selftest sets `0.02`.

If a real-path reply fails mid-exchange, the client receives
`error {code: "executor_unavailable", id}` for that exchange; the server
keeps serving.

## Invariants

- **Guarded imports:** `triforce.server` imports cleanly without fastapi
  installed; `uvicorn triforce.server.app:app` then fails with an actionable
  install hint instead of an ImportError.
- **Simulated Executor:** the protocol is always served, LLM or not.
- **Stateless per connection:** no session resume or replay. After
  `server.hello`, push current `agent.state` and `system.mode` snapshots.
- Bind `127.0.0.1` only — never `0.0.0.0`.
