# Design: add-model-command

## Precedence

Session choice, saved choice, `model` in `agents.yaml`, then that agent's
`fallback` when the first of these cannot be served. An agent whose row names no
cloud model is local only: the command refuses a cloud model for it, and the
router ignores one found in the file.

## Storage

`memory/model_pins.json`, `{agent: {model_id, set_at}}`, written atomically. An
unreadable file counts as no choices. The older proposal stores OKF `Preference`
documents, which wait on `adopt-okf-knowledge`. Session choices are a dict in the
chat server process. Saving drops the session choice, or it would hide the new one.

## Applying a change

The Executor is the only table agent the chat server runs. Each connection has its
own copy of it and looks at the choice before every message, so:

- a change applies from the next message on every connection;
- a request that is running keeps its model, also when another connection changes it;
- an agent on its fallback returns to the chosen model once that can be served;
- a conversation on its chosen model stays there when a health check fails. A slow
  probe must not move a local conversation to the cloud.

Other processes read the saved file when they build their agents.

## Can the model be served?

The LM Studio health check also keeps the ids it lists, so a model that is not
downloaded counts as not served. When the list is empty or unreadable, only the
health check decides.

## Where it is parsed

`triforce/server/app.py`, before the responder. The command works with the real
Executor, DurableHand and the demo, and it waits its turn behind a running reply.
