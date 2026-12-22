## ADDED Requirements

### Requirement: Website pages for documents
A writer SHALL be able to give a document a page path, a one-line search description of at most 300 characters and an optional menu position from 1 to 10,000, in the web app or over MCP. Translations of one article SHALL share the path and position. The system MUST refuse a path another article of the same profile uses, a path with anything but lowercase letters, digits, hyphens and separating slashes, and an edit based on an older version of the page. Saving a page MUST NOT publish it.

#### Scenario: Move an article
- **WHEN** a writer changes the page path of an article that has a translation on the website
- **THEN** both languages use the new path in the next build

#### Scenario: Take one language off the website
- **WHEN** a writer removes the page of a translation
- **THEN** the other languages keep theirs

#### Scenario: A document is revised
- **WHEN** a new revision of a document is saved
- **THEN** its page path, description and position stay as they were

### Requirement: Websites built from current documents
When a website project contains no source pins, the system SHALL supply it with the current revision of every document of the profile that has a page path, together with the approved media those documents place and their captions. It MUST refuse the build when one of those documents or media items is unreviewed, out of date or not approved for the audience. The review SHALL name the documents left out because they have no page path. A project with source pins SHALL keep building exactly the pinned revisions.

#### Scenario: Publish a correction without a commit
- **WHEN** a reviewed revision of a document on the website is saved and an administrator builds the unchanged project again
- **THEN** the build contains the new text for the administrator to review and confirm

#### Scenario: A document changes after the review
- **WHEN** a document in a reviewed build gets a newer revision before the administrator confirms
- **THEN** confirmation fails before any file is uploaded

#### Scenario: Return to an older commit
- **WHEN** an administrator selects a commit of the project that still has source pins
- **THEN** the build uses those pins and ignores the page paths
