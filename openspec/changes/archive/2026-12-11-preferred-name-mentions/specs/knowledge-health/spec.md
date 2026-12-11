## MODIFIED Requirements

### Requirement: Settled marking
The system SHALL report `settled_at` on a listed statement as the time the connect pass or an outside agent last looked at it, while that look still holds: the outcome was not `skipped` and the statement's text is unchanged; and, for a statement that no statement link leads from or to and no link's `when` condition names, no statement weighed for it has changed or been deleted since, and no other statement naming one of its concepts has been written since. Otherwise `settled_at` is null.

#### Scenario: Neighbour changes after a look
- **WHEN** the connect pass looked at a statement without links and a statement it weighed for it is later edited
- **THEN** that statement's `settled_at` becomes null

#### Scenario: Neighbour of a linked statement changes
- **WHEN** the connect pass looked at a statement that has a link and names no concept, and a statement it weighed for it is later edited
- **THEN** that statement keeps its `settled_at` and is not offered as a next statement to connect

### Requirement: Release memory
The system SHALL remember each `proposed`, `no_link`, `answered`, `resolved` or `not_applicable` release, in the same memory the connect pass uses, so the item is not offered again (to agents or as a next statement to connect) until the statement's text changes or, for a statement without links, a neighbour the claim offered or a statement naming one of its concepts changes, or for a gap until its text or the statement it is about changes or a person reopens a gap the release closed; a `skipped` item is offered again at once.

#### Scenario: Skipped item
- **WHEN** a drafter releases an item as `skipped`
- **THEN** the item is offered on the next claim

#### Scenario: No link, then the statement is edited
- **WHEN** an item released as `no_link` has its text edited
- **THEN** it is offered again
