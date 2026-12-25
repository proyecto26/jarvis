# Spec: model-command

## ADDED Requirements

### Requirement: Model Choice From The Chat

The chat server SHALL answer `/model` messages itself and let the user list, show,
set and reset the model of each agent.

#### Scenario: Save a model

- **WHEN** the user sends `/model executor lms-gpt-oss-20b`
- **THEN** the Executor uses that model from the next message
- **AND** the choice survives a server restart

#### Scenario: Reset

- **WHEN** the user sends `/model executor default`
- **THEN** the saved and session choices are removed and `agents.yaml` decides

#### Scenario: Router off

- **WHEN** `DANTE_ROUTER=off` and the user sends any `/model` message
- **THEN** nothing is saved and the reply says it needs `DANTE_ROUTER=on`

### Requirement: Precedence

The router SHALL use the session choice, then the saved choice, then `agents.yaml`,
then the fallback when the chosen model cannot be served, and SHALL log which one
it used.

#### Scenario: Local-only agent

- **WHEN** an agent has no cloud model in `agents.yaml`
- **THEN** a cloud model is refused by the command and ignored in the saved file
