## ADDED Requirements

### Requirement: Website pages for documents
A writer SHALL be able to give a document a page path, a one-line search description of at most 300 characters and an optional menu position from 1 to 10,000, in the web app or over MCP. Translations of one article SHALL share the path and position. Saving a page MUST NOT publish it.

#### Scenario: Move an article
- **WHEN** a writer changes the page path of an article that has a translation on the website
- **THEN** both languages use the new path in the next build

#### Scenario: Take one language off the website
- **WHEN** a writer removes the page of a translation
- **THEN** the other languages keep theirs

#### Scenario: A document is revised
- **WHEN** a new revision of a document is saved
- **THEN** its page path, description and position stay as they were

### Requirement: Website page addresses
The system MUST refuse a page path that another article of the same profile uses. A path MUST contain only lowercase letters, digits, hyphens and separating slashes. The system MUST refuse an edit based on an older version of the page.

#### Scenario: An address is taken
- **WHEN** a writer gives an article a page path that another article of the profile uses
- **THEN** the change is refused and names that article

### Requirement: Websites built from current documents
When a website project contains no source pins, the system SHALL supply it with the current revision of every document of the profile that has a page path, together with the approved media those documents place and their captions. The review SHALL name the documents left out because they have no page path. A project with source pins SHALL keep building exactly the pinned revisions.

#### Scenario: Publish a correction without a commit
- **WHEN** a reviewed revision of a document on the website is saved and an administrator builds the unchanged project again
- **THEN** the build contains the new text for the administrator to review and confirm

#### Scenario: Return to an older commit
- **WHEN** an administrator selects a commit of the project that still has source pins
- **THEN** the build uses those pins and ignores the page paths

### Requirement: Approval of website build inputs
The system MUST refuse a build when one of its documents or media items is unreviewed, out of date or not approved for the audience. It MUST refuse to publish a reviewed build once a document, page or caption it shows has changed.

#### Scenario: An article was never reviewed
- **WHEN** an administrator builds a website that would show an unreviewed document
- **THEN** the build stops and names the document

#### Scenario: A document changes after the review
- **WHEN** a document in a reviewed build gets a newer revision, or its page or a caption it shows changes, before the administrator confirms
- **THEN** confirmation fails before any file is uploaded
