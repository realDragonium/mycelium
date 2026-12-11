## MODIFIED Requirements

### Requirement: Media placement gate
The system MUST refuse a generated document that places media the run was not offered, an image or recording with empty alt text, or a `media:` reference outside image syntax; a manual edit may place any item with alt text that the document's audience may see. A recording SHALL be placed with the same image syntax as an image. The reviewer judges each placed image or recording by its alt text and caption for fit and exposure.

#### Scenario: Unoffered media
- **WHEN** the writer places a media id it was never offered
- **THEN** the emit is refused and the writer is told to place only offered media

#### Scenario: Offered recording
- **WHEN** the writer places an offered MP4 recording as `![Exporting invoices to CSV](media:med_0123456789ab)`
- **THEN** the emit is accepted

### Requirement: Rendering media in documents
The system SHALL render a `media:` image in a document's `body_html` from the media content route, so each reader's own audience check applies: an image as an image, and an MP4 or WebM recording as a video player with controls that does not start by itself and is labelled with the alt text. The system SHALL render any other image in a document as its alt text only.

#### Scenario: External image link
- **WHEN** a document body contains `![Logo](https://example.test/logo.png)`
- **THEN** its `body_html` shows the text `Logo` and loads no external image

#### Scenario: Placed recording
- **WHEN** a document body places an MP4 recording with alt text `Exporting invoices to CSV`
- **THEN** its `body_html` holds a video player with controls whose source is the item's content route and whose label is `Exporting invoices to CSV`

### Requirement: Media in published documents
The system SHALL commit each image or recording a published document places beside the Markdown as `<file stem>-media/<id>-v<version>.<ext>`, link an image by that relative path as an image and a recording as a plain link, and map those links back to `media:` references when reading the published copy; publishing MUST be refused when a placed item was deleted, or its bytes are missing, or the audience the document was written for may no longer see it.

#### Scenario: Publishing a document with a screenshot
- **WHEN** `docs/exporting-invoices.md` places media `med_0123456789ab` at `content_version` 2
- **THEN** the pull request also adds `docs/exporting-invoices-media/med_0123456789ab-v2.png`

#### Scenario: Publishing a document with a recording
- **WHEN** `docs/exporting-invoices.md` places the MP4 recording `med_0123456789cd` at `content_version` 1 with alt text `Exporting invoices to CSV`
- **THEN** the pull request adds `docs/exporting-invoices-media/med_0123456789cd-v1.mp4` and the Markdown holds `[Exporting invoices to CSV](exporting-invoices-media/med_0123456789cd-v1.mp4)`

#### Scenario: Image relabelled away
- **WHEN** a placed image is relabelled so the document's external audience may not see it
- **THEN** publishing is refused naming the media
