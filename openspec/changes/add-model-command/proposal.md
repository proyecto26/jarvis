# Proposal: add-model-command

## Why

Changing an agent's model takes an edit to `triforce/llm/agents.yaml` and a
restart. The user should be able to do it from the chat (issue #9).

## What Changes

- A `/model` command in the chat shows and sets the model per agent.
- Saved and session choices outrank the agent table. The decision log records
  where each model came from.
- `set_agent_model` and `clear_agent_model` keep the names from
  `add-model-preferences-and-topic-routing`. This change replaces the runtime
  preference part of that proposal. Its topic classifier is not included.

## Out of Scope

An allowlist per agent, the DurableHand chat model, a CLI outside the chat, and
topic routing.
