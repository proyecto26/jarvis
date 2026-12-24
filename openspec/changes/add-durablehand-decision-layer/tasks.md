# Tasks

## 1. LM Studio provider
- [x] 1.1 `triforce/llm/providers/lmstudio.py` (OpenAI-compatible; tools; json_schema; usage)
- [x] 1.2 Register in `providers/registry.py`
- [x] 1.3 `models.yaml` entries for installed LM Studio models
- [x] 1.4 Tests with a mocked HTTP transport

## 2. Decision layer
- [x] 2.1 `triforce/decision/types.py` (Question, Answer, ActionProposal, GateResult)
- [x] 2.2 `ActionGate` with thresholds + default-deny allowlist
- [x] 2.3 Rule, LM Studio and jevos backends
- [x] 2.4 Tests for gate thresholds and backends (mocked)

## 3. Desktop adapter
- [x] 3.1 `triforce/desktop/adapter.py` (exe resolution, run, envelope)
- [x] 3.2 Candidate projection, argv builder, retry semantics
- [x] 3.3 Tests (no real desktop calls)

## 4. DurableHand
- [x] 4.1 Pure core: Meter, Budget, profiles, prompts, memory ops
- [x] 4.2 Activities: llm_turn, decide_shell, run_shell
- [x] 4.3 `DurableHandWorkflow` + worker registration
- [x] 4.4 Tests for the core; workflow test with Temporal test env if available

## 5. Gemini error classification
- [x] 5.1 `classify_gemini_error` + use in `generate_content`
- [x] 5.2 Tests

## 6. Review hardening (seldon/Codex rounds 1-2, security review)
- [x] 6.1 Allowlist ceiling for automatic shell execution (`decision/shell_policy.py`)
- [x] 6.2 Missing decision answers fail closed
- [x] 6.3 Single-use approval nonce; workflow-owned call ids
- [x] 6.4 Unknown-outcome barrier; Windows Job Object lifetime binding
- [x] 6.5 Workdir validation; budget re-check after waits
- [x] 6.6 `scope:direct` models excluded from router candidates
- [x] 6.7 Cascade decision backend (`/v1/systemone` → LM Studio)

## 7. Follow-ups (not in this change)
- [ ] 7.1 `desktop` tool inside DurableHand (observe → decide → act → verify)
- [ ] 7.2 Judge bridge consuming `pending_approval`
- [ ] 7.3 Gemini adapter that round-trips tool calls (Ollama dropped: local models run on LM Studio)
- [x] 7.4 Sandbox boundary for approved commands (Docker, first cut: design §13)
- [ ] 7.5 Calibration set for the decision model (≥200 labelled commands)
- [x] 7.6 Route the UI chat path through the Judge/gate (local Judge reviews the
      request before anything starts: design §16; no per-action review)
- [x] 7.8 UI chat can hand a message to a sandboxed DurableHand task
      (`DANTE_CHAT_BACKEND=durablehand`, `require_sandbox`, `progress` query).
      The Judge joined this path in 7.6.
- [ ] 7.7 Kev-4B via llama.cpp `llama serve` as the primary System-One backend
