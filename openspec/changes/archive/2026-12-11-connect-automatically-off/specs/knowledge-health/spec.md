## MODIFIED Requirements

### Requirement: AI curation pass
The system SHALL run a background curation pass on the Connecting statements model as the curation agent `model:<model>`, only while that action runs on a server model with credentials, metering its calls as the connect action. Each step SHALL have its own setting, default off and read as off when unsaved: `decide_duplicates`, `describe_concepts`, `act_on_gaps` (rephrase gaps and gaps about drafts) and `connect_automatically` (the connect pass on the next isolated, then unnamed, statements). An upgrade SHALL switch a saved `connect_automatically` off once, leaving the other steps as saved; an admin who switches it on afterwards keeps it on.

#### Scenario: Toggles off
- **WHEN** every curation toggle is off
- **THEN** the pass makes no model call

#### Scenario: Model merges a duplicate
- **WHEN** `decide_duplicates` is on and the model says a statement pair is the same fact
- **THEN** a submitted draft merges the dropped side into the kept one and the pair is released `proposed`

#### Scenario: Model cannot ground a description
- **WHEN** `describe_concepts` is on and the model cites a statement not supplied for the concept
- **THEN** no draft is made and the concept stays available to outside agents

#### Scenario: External agent
- **WHEN** Connecting statements runs on an External agent
- **THEN** the pass does nothing and the items wait in the queue for agents

#### Scenario: Upgrade with automatic connect on
- **WHEN** an instance that saved `connect_automatically` on, with `decide_duplicates` on, is upgraded
- **THEN** `connect_automatically` is off, `decide_duplicates` stays on, and the statements wait in the curation lists

#### Scenario: Switched back on after the upgrade
- **WHEN** an admin switches `connect_automatically` on after that upgrade and the server restarts
- **THEN** it stays on
