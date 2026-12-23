## ADDED Requirements

### Requirement: Ask answers link published guides
An `ask` answer, compact or verbose, SHALL carry `published_documents` when live guides for external audiences cite statements in its provenance: the three guides sharing the most of those statements, ties decided by the question's words. Each guide SHALL appear in every live language, the one closest to the question's words first. The links MUST be added after the run without reaching the model, and an answer without such guides MUST keep its shape.

#### Scenario: A question a guide answers
- **GIVEN** a guide about exporting invoices is live in English and Dutch
- **WHEN** a reader asks in Dutch how to export invoices and the answer rests on statements the guide cites
- **THEN** `published_documents` lists the Dutch page and then the English page

#### Scenario: Only internal guides
- **WHEN** the only guide citing the answer's statements is for an internal audience
- **THEN** the answer has no `published_documents`

## MODIFIED Requirements

### Requirement: Ask tool and compact result
The system SHALL provide the tool `ask(question, depth="standard", verbose=False)` that answers from the knowledge base and by default returns `{outcome: "answered", answer, confidence}`, with `confidence` one of `high`, `medium` or `low`, or `{outcome: "needs_clarification", question}`.

#
