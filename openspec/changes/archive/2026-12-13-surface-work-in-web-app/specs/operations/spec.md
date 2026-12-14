## ADDED Requirements

### Requirement: Web entry points for outstanding work
The web app SHALL link Home to outstanding draft questions, current corrections and document updates, and offer administrators direct access to background job filters. It SHALL make a literal search available by default without starting an Ask request.

#### Scenario: Review corrections
- **WHEN** a submitted draft has corrections held for a curator on its current revision
- **THEN** Home links to the corrections queue and includes that draft in its count

#### Scenario: Inspect external work
- **WHEN** an administrator follows the waiting agent link
- **THEN** Knowledge health opens with the waiting status selected

#### Scenario: Refine a search
- **WHEN** someone submits new text in Find with kind and system filters selected
- **THEN** Find preserves the filters and starts on the first page
