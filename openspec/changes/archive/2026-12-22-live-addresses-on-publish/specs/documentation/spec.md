## ADDED Requirements

### Requirement: Live addresses saved on publishing
When a website built from current documents is the only destination of its profile, a confirmed publication SHALL save the live URL and revision of every document it shows after the upload succeeds. It SHALL clear the report of a document whose page it took down. It MUST NOT change reports for pages it did not upload. A document without a page in its own language keeps its report.

#### Scenario: A new article goes live
- **WHEN** an administrator confirms a website that shows a new document
- **THEN** readers can find the document at its public address without anyone reporting the deployment

#### Scenario: An article leaves the website
- **WHEN** a document no longer has a page path and the administrator publishes the next build
- **THEN** its live report is cleared

#### Scenario: An upload fails
- **WHEN** storage rejects part of the upload
- **THEN** no new address is saved until publishing succeeds

#### Scenario: Several websites show the same profile
- **WHEN** the profile also has a preview destination
- **THEN** publishing changes no live reports and a person records them

### Requirement: Website changes by document
Before confirmation, the review of a website whose live addresses are saved SHALL list the new, changed, moved and removed documents with their addresses. It SHALL count separately the documents whose text is the same, and SHALL name documents whose page was not found.

#### Scenario: One article adds a menu item to every page
- **WHEN** a build adds one article and its menu link changes all other pages
- **THEN** the review shows one new document and counts the others as having the same text
