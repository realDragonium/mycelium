## MODIFIED Requirements

### Requirement: Ambiguous names are not mentions
A single-token name SHALL be ambiguous when its token is a stop word, or at least 5 characters long and ending in "ed", or at most 6 characters long unless it is its concept's preferred name or the plural generated from it; multi-word names never are. A match through an ambiguous name MUST NOT become a mention unless a historical curator approval for that statement and name exists and still matches. When a concept's preferred name changes, the system SHALL recompute the mentions of statements containing the old or the new name in the background. Neither mentions nor possible matches create statement links.

#### Scenario: Short alias
- **WHEN** the alias "SSO" matches a statement and no approval exists
- **THEN** the statement does not mention that entity through "SSO"
- **AND** the match appears as `possible` in mention candidates

#### Scenario: Short preferred name
- **WHEN** a concept's preferred name is "plan" and a statement says "The plans renew monthly"
- **THEN** the statement mentions that concept

#### Scenario: Preferred name that reads as a verb
- **WHEN** a concept's preferred name is "Rejected" and a statement says "The export is rejected"
- **THEN** the statement does not mention that concept
- **AND** the match appears as `possible` in mention candidates

#### Scenario: Short alias becomes the preferred name
- **WHEN** a curator makes the alias "SSO" its concept's preferred name
- **THEN** existing statements containing "SSO" come to mention that concept once the background recompute runs
