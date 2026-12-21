# Proposal: DurableHand harness + System-One decision layer + desktop control

## Why

Research done 2026-12-10 (FreeHand arXiv 2612.02442, temporal-agent-kit 0.15,
vercel-labs/agent-desktop 1.3.1, TypeSafe Jev / open Jev-style models) exposed
five gaps in DANTE:

1. **No meter / budget.** Temporal workflows cap iterations but never measure
   tokens, cost or wall-clock. `cost_per_1k_tokens_usd` in `models.yaml` is unused.
   FreeHand shows a per-turn meter line lets a strong model self-regulate
   (−45% cost vs first-party harnesses).
2. **Over-prescribed harness for strong models, under-scaffolded for weak ones.**
   FreeHand's own Table 8 shows the minimal harness *loses* on weaker models
   (e.g. 34.9% vs 41.6%). DANTE mixes cloud Gemini 3.x and small local models,
   so the harness must be tier-aware, not one-size.
3. **The Judge's verdict is prompt-only.** No provider supports structured
   output; the UI chat path (`server/executor.py:191`) runs `executor_agent`
   with no Judge at all. There is no fast, calibrated "should this action run?"
   decision — exactly what Jev-style System-One models provide.
4. **No local OpenAI-compatible provider.** The user runs 24 models in LM Studio
   (RTX 5090, 32 GB) but the router only knows Gemini + Ollama.
5. **The Executor cannot act on the desktop.** agent-desktop 1.3.1 is installed
   and works on Windows via UI Automation, but nothing in DANTE drives it.

## What changes

- **`lmstudio` provider** (OpenAI-compatible `/v1/chat/completions`) with tool
  calls, `response_format: json_schema` structured output and token-usage
  capture. Registry entries for installed models (gpt-oss-20b, qwen3.8-27b,
  glm-4.7-flash, nemotron-3-nano-4b).
- **`triforce/decision/` — System-One decision layer.** A `DecisionModel`
  protocol answering bounded questions (`choice`, `yes/no`, `score`) with
  calibrated confidence, never free text. Backends: (a) local `jevos`
  (`POST /v1/systemone`, MIT, ~0.6 GB, opt-in), (b) LM Studio json_schema
  fallback, (c) a deterministic rule backend for tests/offline. A pure
  **`ActionGate`** applies agent-desktop's documented thresholds
  (ordinary ≥0.70, destructive ≥0.90, hard floor 0.55, destructive ⇒
  Judge escalation) and maps to the Judge's weight/reversibility.
- **`triforce/desktop/` — agent-desktop adapter.** Subprocess wrapper of the
  native exe (no shell), JSON envelope parsing, candidate projection
  (`id, role, name, states, actions`, values dropped), closed
  `ALLOWED_ACTIONS` → argv table (model strings never reach argv unchecked),
  `disposition.retry` handling (only `not_delivered` is retryable).
- **DurableHand** (`triforce/durablehand/`): a FreeHand-style loop on Temporal.
  One `shell` tool executed as a heartbeating activity, model-editable memory
  (transcript notes kept in workflow state, durable by replay), a meter line
  appended each turn (turn, context tokens, cumulative in/out tokens, USD,
  elapsed from `workflow.now()`), hard budgets (max turns / USD / minutes),
  and **tier-aware scaffolding**: `freehand` profile (minimal prompt) for
  `tier:cloud`/`role:deep` models, `scaffold` profile (explicit plan→act→verify
  steps + short timeouts) for small local models. Every shell command and
  desktop action passes the `ActionGate` before running.
- **Gemini error classification**: 4xx other than 408/429 become
  non-retryable (pattern from temporal-agent-kit 4b8798d).

## Out of scope (follow-ups)

- Routing the UI chat path through the Judge (tracked; needs UX decision).
- Training/fine-tuning a Jev-style head on DANTE's own Judge journal.
- Meta Universal Brain Model integration (separate evaluation).
- Adopting temporal-agent-kit as a dependency (pre-alpha, breaking changes in
  0.12/0.15; we copy patterns instead).

## Impact

New packages `triforce/decision`, `triforce/desktop`, `triforce/durablehand`;
new provider file; additive edits to `providers/registry.py`, `models.yaml`,
`temporal/worker.py`, `temporal/activities.py`. No behaviour change unless the
new workflow/provider is used. `jevos` and agent-desktop are optional runtime
deps detected at call time.
