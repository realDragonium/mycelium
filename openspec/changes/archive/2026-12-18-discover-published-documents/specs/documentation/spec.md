## ADDED Requirements

### Requirement: Readers can filter published guides

Readers SHALL be able to call `search_published_documents` over MCP and HTTP with an optional question, locale, audience ID and up to 100 statement IDs. The filters combine. Search matches words in the deployed title and body, preferring title matches. The locale must match exactly after normalization. When statement IDs are supplied, the deployed revision must cite at least one of them.

#### Scenario: A reader wants a particular translation
- **GIVEN** a guide is live in English and Dutch
- **WHEN** the reader searches for a matching Dutch phrase and locale `nl-NL`
- **THEN** they receive only the Dutch publication
- **WHEN** that publication is withdrawn
- **THEN** the same search returns no result

### Requirement: Search results describe the live revision for the selected audience

Search SHALL default to external audiences. An explicit audience ID selects that audience alone. Unknown audiences, withdrawals and unconfirmed publications SHALL be excluded. Each result SHALL include the document ID, title, lead excerpt, URL, locale, audience, deployed and current revision numbers, deployed source freshness and whether the deployed translation trails its source.

#### Scenario: An edit changes who the guide is for
- **GIVEN** revision 1 is live for external readers and revision 2 is an internal draft
- **WHEN** a reader searches for a word unique to revision 2
- **THEN** the guide does not match
- **WHEN** the reader searches by a statement cited only in revision 1
- **THEN** they receive the live title, excerpt, link and audience for revision 1 with its own freshness and current revision 2

### Requirement: Readers can limit published guide results

Search SHALL default to five documents, accept limits from 1 to 100 and indicate truncation.

#### Scenario: More guides match than the reader requested
- **GIVEN** six published guides match a query
- **WHEN** the reader searches without specifying a limit
- **THEN** the response contains the first five results and `truncated` is true

### Requirement: Statements point to guides that cite them

Statement search, lookup by ID, literal search and statement lists SHALL include up to three reported external publications per matching statement, with the total when truncated. Each link SHALL identify the deployed revision, title, URL, locale, audience and freshness. A statement with no such publication keeps its existing response shape. Generated articles SHALL remain outside the evidence used by model loops and audience-scoped documentation tasks.

#### Scenario: A rollback restores earlier citations
- **GIVEN** a live guide cites the statement about downloading invoices
- **WHEN** its deployment is rolled back to a revision citing only the statement about signing in
- **THEN** the guide appears on the sign-in statement and disappears from the download statement

#### Scenario: A writing agent reads a statement
- **GIVEN** an external guide cites a statement
- **WHEN** a documentation task retrieves the statement as evidence
- **THEN** it receives the statement without publication links
