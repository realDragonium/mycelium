# documentation Specification

## Purpose
Project accepted knowledge into audience-scoped, reviewed documents: writing profiles and their templates, background documentation runs with grounding and review gates, immutable revisions, freshness and automatic maintenance, documentation planning, and publication to GitHub pull requests. Generated documents are outputs and never feed back as evidence.

## Requirements

### Requirement: Writing profiles are guideline-set rows
The system SHALL store writing profiles as `guideline-set` rows named `<set>/<slot>`. Profile settings use `guidance`, `exposure`, `audience`, `settings/locale`, `destinations`, `maintenance`, `planning`, `plan_review`, `delivery`, `delivery_destination` and `recovery`. Each other slot names a document type and holds its template. The `destinations` row holds one destination name per line.

#### Scenario: Listing what a profile can write
- **WHEN** the live rows are `billing-docs/guidance`, `billing-docs/exposure`, `billing-docs/how-to` and `billing-docs/reference`
- **THEN** the catalogue offers profile `billing-docs` with document types `how-to` and `reference`
- **AND** `guidance` and `exposure` are not offered as document types

#### Scenario: Writing in a locale
- **WHEN** a profile has locale `nl-BE`, a document template named `locale` and the writer requests no other locale for a new article
- **THEN** the writer and reviewer receive `nl-BE` as the document language, including alt text
- **AND** the catalogue keeps `locale` as a document type

#### Scenario: Retired rows leave the catalogue
- **WHEN** every row of a profile is retired
- **THEN** the profile is no longer offered to runs, planning or the generate form

### Requirement: Profile names and reserved slots
The system MUST refuse profile and template names that are blank, contain `/` or have surrounding whitespace, MUST refuse a template named `guidance`, `exposure`, `audience`, `maintenance`, `planning`, `plan_review`, `delivery`, `delivery_destination`, `recovery` or `destinations`, MUST refuse duplicate template names within one save, and MUST refuse a maintenance text other than `manual`, `propose` or `auto-revise`; a stored maintenance text that is not one of those reads as `manual`.

#### Scenario: Reserved template name
- **WHEN** a writer saves a profile with a template named `recovery`
- **THEN** the save is refused and nothing is written

### Requirement: Profile save is versioned and conflict-checked
The system SHALL save a profile through `PUT /api/documentation/profiles/{name}` with its guidance, exposure, audience, optional locale, maintenance policy, templates and the profile `revision` the editor read; the save appends a new version only for slots whose text changed, retires slots the body no longer contains, and is refused with 409 when the stored profile revision differs. A save carrying no guidance, exposure, audience or template is refused.

#### Scenario: Two editors save the same profile
- **WHEN** two writers load profile `billing-docs` and the first saves a template change
- **THEN** the second save with the old `revision` is refused with 409 and stores nothing

#### Scenario: Unchanged slot
- **WHEN** a save repeats a slot's current text
- **THEN** no new version of that slot is appended

### Requirement: Profile edit roles
The system MUST require a real writer or admin to save a profile or a profile text, MUST require an admin to remove an existing slot, to retire a profile (`DELETE /api/documentation/profiles/{name}`), to retire a text (`retire_prompt_text`), to change the audience or the destinations of an existing profile or to save an `audience` or `destinations` text directly, and MUST refuse an `audience` value that is not a live audience id.

#### Scenario: Writer removes a template
- **WHEN** a writer saves profile `billing-docs` without its existing `reference` template
- **THEN** the save is refused for lacking the admin role

#### Scenario: Writer changes the audience
- **WHEN** a writer saves an existing profile with a different `audience`
- **THEN** the save is refused for lacking the admin role

#### Scenario: Writer widens the destinations
- **WHEN** a writer saves an existing profile that publishes only to `staff-wiki` with no destinations
- **THEN** the save is refused for lacking the admin role

### Requirement: Default profile protection
The system MUST refuse to retire the configured default profile (the documentation setting `guideline_set`, default `kb-authoring`) or to remove its last template, until another default profile is selected.

#### Scenario: Retiring the default
- **WHEN** an admin retires the profile configured as the default
- **THEN** the request is refused with a message to choose another default first

### Requirement: Profile readiness view
The system SHALL report, for each profile from `GET /api/documentation/profiles`, its `revision`, `retired`, `ready`, `effective_audience`, `retired_templates` and `issues`; a profile is ready only when it has at least one valid template and a live effective audience, and issues name a missing template, missing guidance, missing disclosure rules, or a retired audience. The listing also reports `can_write`, `can_retire` and `default_profile`.

#### Scenario: Profile without a template
- **WHEN** a profile has guidance but no template
- **THEN** it is listed with `ready` false and an issue asking for a template

### Requirement: Profile text history and restore
The system SHALL keep every version of a profile text and of the editable loop instructions, list them through `GET /api/documentation/prompts/history`, save one text through `PUT /api/documentation/prompts` with the expected current `revision` (its version number, 0 for a new text), and restore an earlier version through `POST /api/documentation/prompts/restore` as a new version; a stale `revision` is refused with 409.

#### Scenario: Restoring an earlier template
- **WHEN** a writer restores version 2 of `billing-docs/how-to` while version 4 is current and supplies revision 4
- **THEN** version 5 is appended with version 2's text

#### Scenario: Text outside the editor's scope
- **WHEN** a caller saves a text that is neither a `guideline-set` row nor a loop instruction doctrine through these routes
- **THEN** the save is refused

### Requirement: Requesting a documentation run
The system SHALL expose `request_documentation(prompt, guideline_set?, document_type?, provider?, anchor_entity_id?, locale?, source_document_id?, source_revision?)`, advertised over MCP and mirrored as `POST /api/documentation/runs`, which admits a background run and returns its run row immediately with `status` `running` or `queued`.

#### Scenario: Request without profile or type
- **WHEN** a writer calls `request_documentation(prompt="How to export invoices as CSV")`
- **THEN** a run row with an id prefixed `drn_` is returned before any document is written
- **AND** its `guideline_set` and `document_type` stay null until the run resolves them

### Requirement: Documentation run roles
The system MUST require a real writer or admin role (a drafter does not qualify) to request, revise, retry or publish documents and to start, approve, retry or dismiss plan items; any authenticated caller may read runs, documents, revisions, plans, destinations and the maintenance feed, subject to audience scoping.

#### Scenario: Drafter requests a document
- **WHEN** a drafter calls `request_documentation`
- **THEN** the call is refused with a role error and no run is created

### Requirement: Request validation at the door
The system MUST refuse a documentation request whose prompt is blank or longer than the documentation prompt limit (`max_prompt_chars`, default 2000), whose `guideline_set` is not configured, whose `document_type` is not a template of the named set, or whose `anchor_entity_id` names no existing entity; the refusal happens before any run row exists and names the configured alternatives for an unknown set or type.

#### Scenario: Unknown document type
- **WHEN** a writer requests `guideline_set="billing-docs"` and `document_type="tutorial"` and that set has no `tutorial` template
- **THEN** the request is refused listing the types `billing-docs` can write

#### Scenario: Prompt over the limit
- **WHEN** the prompt is 2500 characters and the limit is 2000
- **THEN** the request is refused rather than truncated

### Requirement: Model choice for a run
The system SHALL take `provider` `claude`, `openai` or `agent` per request, defaulting to the saved documentation model settings (default `claude`), record the provider, model and reasoning effort on the run, and refuse the request when no model is configured for a provider the run needs or that provider is unavailable; a run never switches provider on failure. `list_documentation_models` reports the default provider and each provider's model, availability and reason.

#### Scenario: GPT selected without a model
- **WHEN** a writer requests `provider="openai"` and no OpenAI documentation model is configured
- **THEN** the request is refused asking to choose an OpenAI documentation model

### Requirement: Agent runs
The system SHALL have a run with provider `agent` written by an outside agent (see agent-tasks), needing a model only when the server reviews it; it is the default while documentation is set to External agent, and `list_documentation_models` lists `agent` while documentation is set to External agent.

#### Scenario: Explicit server provider while External agent is selected
- **WHEN** documentation is set to External agent and a writer requests `provider="claude"`
- **THEN** the run is written on the server with the Claude documentation model

### Requirement: Run concurrency and queueing
The system SHALL run at most the saved documentation active-run limit (`documentation_runs`, default 2) at once; a run admitted beyond it is stored `queued` with a `queue_position` (1 starts next) and starts in admission order when a running one finishes. While running, a run also waits for a shared model-loop slot and stays `running` while it waits.

#### Scenario: Third concurrent request
- **WHEN** two runs are running and a third is requested with the limit at 2
- **THEN** the third returns `status` `queued` with `queue_position` 1
- **AND** it starts when one of the running runs finishes

### Requirement: Run status derivation
The system SHALL report each run's `status` as `queued` before it starts, `waiting_for_agent` while an outside agent's task serves it, `running` until it finishes, then `document_written`, `nothing_written` or `failed` from its outcome, except that a run whose written document has since been rewritten by another run reports `document_superseded` while its stored `outcome` stays `document_written` and `document_superseded` is true.

#### Scenario: A later run revises the document
- **WHEN** run A wrote document D and run B later writes a new revision of D
- **THEN** `get_documentation_run(A)` reports `status` `document_superseded` and `outcome` `document_written`

### Requirement: Waiting agent runs take no run slot
The system SHALL give a `waiting_for_agent` run no `queue_position` and not count it against the active-run limit.

#### Scenario: Agent run before it is written
- **WHEN** a run is requested with provider `agent`
- **THEN** it reports `status` `waiting_for_agent` until the agent's document is saved or refused

### Requirement: Run listing and detail
The system SHALL list the newest 100 runs by default with `draft_chars` instead of draft text. `get_documentation_run(run_id)` and `GET /api/documentation/runs/{run_id}` SHALL return the refused draft title and body, error, summary, review notes, profile snapshot and retry eligibility. An unknown run is an error (404 over HTTP).

#### Scenario: An older external run
- **WHEN** a caller uses search, status and page on the web or through `list_documentation(kind="runs")`
- **THEN** the caller can reach the entire matching history in pages of 50

#### Scenario: Reading a refused run
- **WHEN** a run's document failed review
- **THEN** `get_documentation_run` returns the refused `draft_title` and `draft_body` beside the findings in `error`

### Requirement: Restart admits unfinished runs again
The system SHALL, when the server starts, admit every unfinished documentation run again under its own run id and in its original admission order, restarting a running one from scratch with the current documentation model and writing profile. A run waiting for an outside agent keeps waiting.

#### Scenario: Server restarts mid-run
- **WHEN** the server restarts while a run is running and another is queued behind it
- **THEN** the running run starts again first and the queued run keeps its place behind it

#### Scenario: Server restarts while an agent run waits
- **WHEN** the server restarts while a run is `waiting_for_agent`
- **THEN** the run still reports `waiting_for_agent`

### Requirement: Runs that cannot be admitted after a restart
The system SHALL finish a run that had already written its document as `document_written`, and SHALL fail a run that cannot be admitted again with an error that names the reason and says Retry starts it again. In quarantine no run is admitted again; each fails with an error saying so.

#### Scenario: A run cannot be admitted again
- **WHEN** the server restarts while a run is queued and its documentation model has no key any more
- **THEN** the run reports `status` `failed` with an error naming the missing key and saying Retry starts it again

#### Scenario: Server restarts in quarantine
- **WHEN** the server starts with `--quarantine` while a run is queued
- **THEN** the run reports `status` `failed` with an error saying the server runs in quarantine

### Requirement: Profile snapshot at admission
The system SHALL capture the documentation instructions, review instructions and all writing profiles at admission and record on the run the selected guidance, exposure, template, audience and their versions (`profile_revisions`, `profile_snapshot`), so edits saved while a run is queued or running do not change that run.

#### Scenario: Template edited during a run
- **WHEN** a writer saves a new `billing-docs/how-to` template while a `how-to` run is queued
- **THEN** that run writes against the template version captured at admission

### Requirement: Guideline set resolution
The system SHALL use a request's named set and type as given; otherwise the run makes one forced model choice among the configured sets and types left open by the request, with the instance's default profile as the stated preference, sends an invalid pair back once, and ends `nothing_written` when it still cannot settle a configured pair, when no set is configured, or when the chosen set's template text is empty.

#### Scenario: Model picks a pair that does not exist
- **WHEN** the resolution turn twice chooses a set and type that do not appear together
- **THEN** the run ends `nothing_written` without falling back to an unconfigured set

### Requirement: Runs read only within the profile's audience
The system SHALL run each documentation run for its profile's audience (see the `audiences` capability), reading only statements, names and media that audience may see, and SHALL end the run `nothing_written` when the profile's audience is no longer configured.

#### Scenario: External profile
- **WHEN** a profile writes for an external audience and a cited statement is internal-only
- **THEN** the run's reads never return that statement and its emit cannot cite it

### Requirement: Runs are read-only over knowledge
The system MUST offer the writing model only read tools (`search_statements`, `get_statements`, `get_entity`, `list_statements`, `grep_statements`, `discover_facts`, `list_link_types`, `list_entity_link_types`, `list_statement_kinds`), `report_knowledge_gap` and the terminal `emit_document`, so a run can file knowledge gaps but cannot change statements, entities or links or enter the draft pipeline.

#### Scenario: Unsupported section
- **WHEN** the template asks for a section the knowledge base cannot support
- **THEN** the run may file a knowledge gap with `report_knowledge_gap`
- **AND** no statement or draft is created

### Requirement: Concept-anchored opening read
The system SHALL, for a run about a concept (an anchored request, or a revision of an anchored document), read the concept's names and description and up to 200 statements that mention it before the first writing turn and give them to the writer as already retrieved; an opening search of the prompt (`recon_k` results per part, default 30) also runs and counts toward the operation cap.

#### Scenario: Anchored request
- **WHEN** a writer requests a document with `anchor_entity_id` set to the SSO concept
- **THEN** the writer's first message carries the SSO concept's names and the statements mentioning it
- **AND** those statements may be cited without further reads

### Requirement: Grounding gate on emit
The system MUST refuse to record an emitted document whose title is blank or has no letters or digits, whose body is blank, that cites no statement ids, that cites an id outside the run's audience or one the run never retrieved, or that uses internal vocabulary (the word `substrate`, `stm_`/`ent_` ids, or tool names); a refused emit is sent back to the writer up to 3 times, after which the run ends `nothing_written`.

#### Scenario: Citation the run never read
- **WHEN** the writer emits a document citing a statement id no read returned
- **THEN** the emit is refused and the writer is told to retrieve it or cite only what it read

#### Scenario: Document resting on nothing
- **WHEN** the writer emits a document with empty `statement_ids`
- **THEN** no document is recorded

### Requirement: Independent review gate
The system MUST put every grounded document through a separate review conversation, without the writer's conversation, that reports `exposure` (`pass`, `fail`, or `unchecked` when the profile has neither exposure rules nor an audience) and `conformance` (`pass` or `fail`) with findings; the document is recorded only when exposure is not `fail` and conformance is `pass`, and a review that cannot run or is malformed refuses it.

#### Scenario: What the reviewer sees
- **WHEN** a grounded document is reviewed
- **THEN** the reviewer receives the request, the title and body, each cited statement's id, kind and text, the profile's exposure rules, template and audience, and the alt text of placed media
- **AND** it does not receive who changed the statements or when

#### Scenario: Review fails once
- **WHEN** the first review fails conformance
- **THEN** the writer gets one fresh attempt briefed with the findings
- **AND** a second failure ends the run `nothing_written` with the findings in `error` and the refused draft kept on the run

### Requirement: Run budgets
The system SHALL bound each run by the documentation limits (operation cap default 150, wall clock default 900 seconds, `max_tokens` default 32000 per turn, per-call timeout and retries) and, when a budget is exhausted or the model fails, make one final forced emit that still passes the grounding and review gates, ending `nothing_written` when it does not.

#### Scenario: Wall clock exhausted
- **WHEN** a run reaches its wall-clock budget before emitting
- **THEN** it makes one forced emit attempt and records nothing unless that document passes both gates

### Requirement: Run summary and trace
The system SHALL record on each run a `summary` with `activity` while running, `turns`, `duration_s`, `tokens`, `statements_retrieved`, `statements_cited`, `gaps_filed` and, for a refused review, `review_findings`; when `MYCELIUM_DOCGEN_TRACE_LOG` names a file, each run also appends one JSON line with its turns, tool calls and per-turn usage keyed by the run id.

#### Scenario: Polling a running run
- **WHEN** a caller reads a running run
- **THEN** `summary.activity` says what the run is currently doing

### Requirement: Document identity and creation
The system SHALL key a document on its guideline set, document type and a slug derived from the title (lowercased, non-word runs replaced by `-`, at most 80 characters), assigning ids prefixed `gdc_`; a creation run whose identity matches a stored document with a different body is refused rather than overwriting it, and a run without a target or anchor never writes into an existing document.

#### Scenario: Two unrelated requests choose the same title
- **WHEN** a second creation run emits title "Exporting invoices" under the same profile and type as an existing document with a different body
- **THEN** the run fails with a write refusal and the existing document is unchanged

### Requirement: Anchored document identity
A concept, profile and document type SHALL identify an article. A repeat request SHALL target the document in the requested locale, using the profile default when omitted. Adding a language to an existing article requires an explicit translation source.

#### Scenario: Repeat anchored request
- **WHEN** an SSO how-to exists in English and Dutch and a writer requests the Dutch how-to for that concept and profile
- **THEN** the run revises the Dutch document and preserves the English document

#### Scenario: Revising an older article without a language
- **WHEN** the only document for a concept, profile and template has no recorded locale and the profile now defaults to Dutch
- **THEN** a repeat request without an explicit locale revises that document in Dutch and preserves its history

#### Scenario: Anchor without profile and type
- **WHEN** a request names an anchor but no `document_type`
- **THEN** the request is refused

### Requirement: Anchors follow concept merges and deletes
The system SHALL move a document's anchor to the surviving concept when concepts merge, unless the survivor already anchors a document of the same profile and type, in which case the merged-away concept's document loses its anchor; deleting a concept clears its anchors; both report `documents_unanchored`, documents keep their bodies and history, and an in-flight run writes under the anchor its concept has by then.

#### Scenario: Merge where both concepts have a document
- **WHEN** concept A and concept B each anchor a `billing-docs` `how-to` and A is merged into B
- **THEN** B's document keeps the identity, A's document becomes unanchored, and `documents_unanchored` is 1

### Requirement: Immutable revisions
The system SHALL store every saved version of a document as an immutable numbered revision with its body, title, cited `statement_ids`, review, run id and parent revision, list them newest first without bodies through `list_document_revisions`, return one with its delivery receipt through `get_document_revision`, and diff a revision against its parent through `GET /api/documentation/documents/{id}/revisions/{revision}/diff`.

#### Scenario: Reading an old revision
- **WHEN** a reader opens revision 1 of a document now at revision 3
- **THEN** revision 1's body and review are returned unchanged

### Requirement: Revising a document
The system SHALL expose `revise_document(document_id, expected_revision, prompt, provider?, update_sources?)`, advertised over MCP, that starts a run revising exactly that revision under the document's own profile and type; it requires a nonblank prompt unless `update_sources` is true, and a stale `expected_revision` is refused (409 over HTTP).

#### Scenario: Stale revision
- **WHEN** a writer revises with `expected_revision` 2 while the document is at revision 3
- **THEN** the request is refused asking to reload, and no run is created

### Requirement: Bringing an out-of-date document current
The system SHALL, for `update_sources=true`, brief the revision with the changed cited statements and placed media (up to 10 statement changes spelled out, each text clipped to 300 characters), appended after any prompt, and refuse when the document is not out of date.

#### Scenario: Nothing changed
- **WHEN** a writer revises a current document with `update_sources=true` and a blank prompt
- **THEN** the request is refused because nothing it cites or shows changed

### Requirement: Retrying a run that wrote nothing
The system SHALL let a writer retry a run whose outcome is `nothing_written` or `failed` through `POST /api/documentation/runs/{run_id}/retry`, starting a new run with the same request, profile, type and concept (or document) that records it as `retry_of`, and that the earlier run's plan item or automatic revision follows; with `with_review_notes` true only the new run's writer is briefed with the refusing review's findings, listed as `review_notes`.

#### Scenario: Retry with notes
- **WHEN** a writer retries a review-refused run with `with_review_notes` true
- **THEN** a new run starts whose `review_notes` hold the earlier failed findings
- **AND** its review reads the unchanged request

#### Scenario: Retrying a written run
- **WHEN** a writer retries a run whose outcome is `document_written`
- **THEN** the retry is refused

### Requirement: Document freshness
The system SHALL report `stale` on `list_generated_documents` and `get_generated_document` with `status` `unknown` (saved before citations were recorded), `current` or `out_of_date`, comparing the cited statement text recorded at review with the current text and the document audience's visibility; `changes` give `statement_id`, `change` (`edited`, `deleted`, `merged`, `no_longer_visible`), `old_text`, `new_text` and `merged_into`, and `media_changes` give `media_id`, `change` and `alt_text`.

#### Scenario: Cited statement edited
- **WHEN** a statement cited by a document's current revision is reworded
- **THEN** the document reports `stale.status` `out_of_date` with an `edited` change carrying old and new text

#### Scenario: Reverted edit
- **WHEN** a cited statement is edited and then edited back to its recorded text
- **THEN** the document reports `current`

### Requirement: Reading documents
The system SHALL list documents newest first without bodies through `list_generated_documents` and return one with its body through `get_generated_document` (advertised over MCP) or `GET /api/documentation/documents/{id}`, each carrying `stale`, `audience`, `current_revision`, `published_revision`, `delivery_status` (`unpublished`, `changes_pending`, `published`, `merged` or `closed`), `pull_request` and `anchor_entity_id`; HTTP reads add rendered `body_html`.

#### Scenario: Newer revision not yet published
- **WHEN** a published document gets a new internal revision
- **THEN** its `delivery_status` is `changes_pending`

### Requirement: Maintenance policy per profile
The system SHALL act on out-of-date documents according to their profile's `maintenance` policy: `manual` does nothing unless the profile's plan review is `ai`, `propose` (and `manual` under an `ai` plan review) adds a high-priority `update` item to the profile's plan briefed with the changes, and `auto-revise` starts a revision briefed with the changes; each out-of-date revision is acted on at most once, and a background sweep runs every 60 seconds and keeps its decisions across restarts.

#### Scenario: Auto-revise after a cited edit
- **WHEN** a statement cited by an `auto-revise` profile's document is edited and stays unchanged for the quiet period
- **THEN** one revision run starts for that document

#### Scenario: Manual profile reviewed by AI
- **WHEN** a statement cited by a document of a `manual` profile whose plan review is `ai` is edited
- **THEN** an update item for that document is proposed to the AI reviewer

### Requirement: Automatic revision guard rails
The system MUST NOT start an automatic revision before the document's changes have been unchanged for `quiet_minutes` (default 30; new changes restart the wait), beyond `revisions_per_day` per profile in any 24 hours (default 5), while the active-run limit is full, or while documentation model credentials are missing; neither policy acts while a hidden cited statement awaits its new label or grant confirmation, or for a document dismissed in the plan.

#### Scenario: Burst of edits
- **WHEN** three cited statements are edited ten minutes apart
- **THEN** a single automatic revision starts 30 minutes after the last change

### Requirement: Automatic republishing
The system SHALL publish a successful automatic revision of a previously published document to the same destination, updating its open pull request or opening a new one, and leave a never-published document internal unless the profile's delivery is `auto`; a refused or failed automatic revision, one a restart interrupted before its run was admitted, or an interrupted or failed publication is reported, and retried only while the profile's recovery is `ai`.

#### Scenario: Published document auto-revised
- **WHEN** an automatic revision of a document with an open pull request is written
- **THEN** the pull request is updated with the new revision and still awaits a person's merge

#### Scenario: Interrupted claim under AI recovery
- **WHEN** a restart interrupts an automatic revision of an `ai`-recovery profile before its run was admitted
- **THEN** a later sweep claims the revision again and starts its run

### Requirement: Maintenance feed
The system SHALL report maintenance activity through `GET /api/documentation/maintenance` with a server snapshot timestamp and every eligible entry, each with document, revision, `action`, `state` (`proposed`, `approved`, `dismissed`, `running`, `revised`, `refused` or `failed`), changes, run, `new_revision`, error, delivery, pull request and `waiting`; entries older than 30 days are omitted unless still waiting on a person.

#### Scenario: Proposal awaiting approval
- **WHEN** a `propose` profile's document went out of date and its item is not yet approved
- **THEN** the feed lists it with `state` `proposed` and `waiting` true

### Requirement: Documentation planning
The system SHALL let a real writer start a plan for a profile through `POST /api/documentation/plans/{guideline_set}` or the MCP tool `request_documentation_plan`, and read it through `GET` on the same path or `get_documentation_plan`. A plan is one background model call by default, or an agent task under External agent, that sees the profile's audience, templates, documents and an overview of what the audience may see; one plan per profile runs at a time.

#### Scenario: Agent requests a plan
- **WHEN** a writer's agent calls `request_documentation_plan("billing-docs")` while documentation planning is set to External agent
- **THEN** a plan is created waiting for an agent and the result carries its `agent_task`

#### Scenario: Agent reads the plan
- **WHEN** a writer's agent calls `get_documentation_plan("billing-docs")`
- **THEN** it gets the plan view the Plan page shows, with items, reviews and uncovered statements

#### Scenario: Second plan while one runs
- **WHEN** a writer starts a plan for a profile that already has one running
- **THEN** the request is refused

#### Scenario: Profile that cannot be planned
- **WHEN** a writer plans a profile without a template, or whose audience was retired
- **THEN** the request is refused and no plan is created

#### Scenario: Restart during planning
- **WHEN** the server restarts while a plan is running
- **THEN** the plan is marked failed with error `orphaned by restart`

### Requirement: Plan items are filtered
The system SHALL keep a proposed plan item only when its template belongs to the profile, its concept is in the overview, an `update` names one of the profile's documents, it draws on at least one statement the audience may see, and it duplicates no existing document, other item or dismissed proposal, up to `max_items` (default 15); the plan reports dropped counts by reason.

#### Scenario: Proposal citing hidden statements only
- **WHEN** the planner proposes a document drawing only on statements the audience may not see
- **THEN** the item is dropped and counted under "no visible statements"

#### Scenario: Create for a concept that already has a document
- **WHEN** the planner proposes creating a `how-to` about the SSO concept and the profile already has one SSO `how-to` in its default language
- **THEN** the item is kept as an update of that document

#### Scenario: Planning a missing translation
- **WHEN** a Dutch profile proposes creating an SSO how-to and the only existing SSO how-to is English
- **THEN** approval starts a Dutch translation while preserving the English document
- **AND** if the English revision or the profile language has changed since planning, approval requires a new plan

#### Scenario: Another translation arrives before approval
- **WHEN** a Dutch translation is planned from an English article and a German translation is added
- **THEN** approval still translates the planned English revision into Dutch
- **AND** if the Dutch translation already exists, approval reports the duplicate without starting a run

### Requirement: Plan view
The system SHALL return a profile's plan through `GET /api/documentation/plans/{guideline_set}` with its audience, latest plan summary, items with their run state, out-of-date documents, up to 25 concepts with at least `coverage_min_statements` (default 10) visible statements and no anchored document of the profile, the visible statement count, statements newly visible since the last plan, and `replan_hint` once that count reaches `replan_hint_statements` (default 25).

#### Scenario: Concept without a document
- **WHEN** the SSO concept has 12 statements the audience may see and no document of the profile about it
- **THEN** it is listed among the concepts without a document

### Requirement: Approving, retrying and dismissing plan items
The system SHALL start each approved item's run through `POST /api/documentation/plan-items/approve` (at most `approve_batch` items, default 2, each reporting its own run or error): `request_documentation` with the item's concept for a `create`, a revision for an `update`, or an `update_sources` revision for a maintenance item; an item is approved once, and a run that cannot start returns it to proposed.

#### Scenario: Batch over the limit
- **WHEN** a writer approves three items with the batch limit at 2
- **THEN** the request is refused

#### Scenario: Maintenance item after a newer revision
- **WHEN** a maintenance item is approved after its document was revised again
- **THEN** that item reports that the document was revised since it was proposed, and stays proposed

### Requirement: Retrying and dismissing plan items
The system SHALL retry an approved item whose run wrote nothing through `POST /api/documentation/plan-items/{id}/retry` (optionally `with_review_notes`), the item following the new run, and remember a dismissal per profile so later plans drop the same proposal; dismissing an out-of-date document lasts until its next revision.

#### Scenario: Dismissed out-of-date document
- **WHEN** a writer dismisses an out-of-date document in the plan
- **THEN** it stops being listed and auto-revised until its next revision

#### Scenario: Dismissed proposal
- **WHEN** a writer dismisses a `create` item and later re-plans
- **THEN** the same proposal is dropped as "dismissed before"

### Requirement: Documentation destinations
The system SHALL publish only to destinations saved by an admin in the documentation settings, each with a unique name, GitHub owner, repository, base branch, path template and credential binding (an environment binding from `MYCELIUM_GITHUB_CREDENTIALS`, mapping a name to `host` and `token_env`, or a GitHub App connection); `list_documentation_destinations` reports names, path templates and coordinates without any credential or environment variable name.

#### Scenario: Path template escaping the root
- **WHEN** an admin saves a destination with path template `../docs/{slug}.md`
- **THEN** the settings save is refused

#### Scenario: Path template fields
- **WHEN** a path template uses a field other than `{slug}`, `{guideline_set}` or `{document_type}`, or starts with `/` or `-`
- **THEN** the destination is refused

### Requirement: Publishing a document
The system SHALL publish a selected revision through HTTP `POST /api/documentation/documents/{id}/delivery` for a real writer, or the MCP tool `deliver_document`, refused unless the document's profile `delivery` is `agents` or `auto`, by committing it to branch `mycelium/docs/<slug>-<document id>` and opening or updating a pull request against the base branch; publication never merges, and a failure leaves the internal document saved and retryable without a new run.

#### Scenario: First publication
- **WHEN** a writer publishes revision 1 of "Exporting invoices" to destination `docs-repo` with template `docs/{slug}.md`
- **THEN** a pull request is opened adding `docs/exporting-invoices.md`
- **AND** the result carries `destination`, `path`, `reference`, `content_revision`, `pull_request_number` and `revision`, and the document reports `published_revision` 1

#### Scenario: Agent delivery off
- **WHEN** an agent calls `deliver_document` for a document whose profile's `delivery` is `people`
- **THEN** the call is refused naming the setting, and nothing is sent to GitHub

#### Scenario: Agent delivery on
- **WHEN** a writer sets the profile's delivery to `agents` and the agent calls `deliver_document` again
- **THEN** the pull request is opened as a person's publication would open it

#### Scenario: Quarantined server
- **WHEN** a writer publishes while the server runs in quarantine (see the `operations` capability)
- **THEN** publication is refused and nothing is sent to GitHub

### Requirement: Profile destinations
The system MUST refuse to publish a document, whoever publishes it and including automatic republishing, to a destination its profile's `destinations` do not name; a profile without destinations publishes to any destination.

#### Scenario: Destination the profile does not name
- **WHEN** a writer publishes a document of a profile whose destinations are `staff-wiki` to destination `help-site`
- **THEN** publication is refused naming the profile's destinations, and nothing is sent to GitHub

### Requirement: Recorded destination is reused
The system SHALL publish a document that was published before only to its recorded destination, repository, branch, path and credential binding, even if the destination settings change, and refuse when that binding or connection is no longer available or no longer authorized for the recorded host or repository.

#### Scenario: Different destination for a published document
- **WHEN** a writer publishes an already-published document to another destination name
- **THEN** publication is refused asking to use its recorded destination

### Requirement: Pull request state tracking
The system SHALL, when a document with a pull request is read, ask GitHub for its state at most once per 60 seconds, record `open`, `merged` or `closed` with `pull_request.refreshed_at`, stop asking once it is merged, and keep the last known state when GitHub cannot be reached.

#### Scenario: GitHub unreachable
- **WHEN** a reader opens a document while GitHub is unreachable
- **THEN** the document is returned with its last known pull request state

### Requirement: GitHub App connection
The system SHALL let only an admin connect GitHub App repositories through the `/api/github` routes, available when `MYCELIUM_GITHUB_APP_ID`, `MYCELIUM_GITHUB_APP_CLIENT_ID`, `MYCELIUM_GITHUB_APP_CLIENT_SECRET`, `MYCELIUM_GITHUB_APP_SLUG`, `MYCELIUM_GITHUB_APP_PRIVATE_KEY_FILE` and `MYCELIUM_GITHUB_APP_CALLBACK_URL` are set; mutating calls must be same-origin JSON requests.

#### Scenario: Non-admin starts a connection
- **WHEN** a writer calls `POST /api/github/start`
- **THEN** the request is refused with 403

#### Scenario: Invalid callback URL
- **WHEN** the callback URL is not HTTPS (HTTP is allowed only on localhost or loopback), does not end in `/api/github/callback`, or uses another origin than the instance
- **THEN** connecting reports that GitHub App setup is incomplete or that the callback must use this instance's origin

### Requirement: GitHub connection setup state
The system SHALL hold connection setup state and temporary user tokens only in server memory for 10 minutes, bound to the admin and browser session, limited to 1000 pending attempts, so an expired setup or a restart requires connecting again; installation tokens are minted on demand, restricted to the selected repository with contents and pull request write permission, and never stored.

#### Scenario: Setup expires
- **WHEN** an admin returns from GitHub more than 10 minutes after starting
- **THEN** the callback reports that setup expired and asks to connect again

### Requirement: Repository choice is verified
The system SHALL offer only repositories, on github.com, that both the App installation (with Contents and Pull requests write permission, not suspended) and the admin's GitHub account can push to, omitting archived and disabled ones, verify the repository and base branch when connecting, and re-verify installation access to the repository on each publish or read; a saved connection cannot be re-pointed to a different repository.

#### Scenario: Archived repository
- **WHEN** an installation includes an archived repository
- **THEN** it is not offered in the repository picker

### Requirement: Disconnecting and restoring connections
The system SHALL disable a connection on disconnect without uninstalling the App or touching documents, publication history or pull requests, refuse publishing through a disabled connection until an admin reconnects it, and restore archived connections disabled.

#### Scenario: Publishing after restore
- **WHEN** an instance archive is restored and a writer publishes through a restored App connection
- **THEN** publication is refused until an admin reconnects that repository

### Requirement: Documentation storage
The system SHALL keep runs, documents, revisions, delivery receipts, plans, plan items, dismissals and maintenance decisions in `mycelium-drafts.db` and profiles and GitHub connections in the prompt store, and include them in instance exports, the documentation tables as the `documentation.json` archive member (see the `storage-and-backup` capability).

#### Scenario: Export includes documents
- **WHEN** an operator exports the instance
- **THEN** the archive contains `documentation.json` with the document library and its revisions

### Requirement: Planning policy per profile
The system SHALL keep a `planning` policy per profile, saved with the profile, and MUST refuse a planning text other than `off`, `propose` or `write`; a missing or unknown planning text reads as `off`.

#### Scenario: Existing profile after the upgrade
- **WHEN** a profile saved before the planning policy existed is read
- **THEN** its planning policy is `off`

### Requirement: Uncovered statements
The system SHALL treat a statement as uncovered for a profile when the profile's audience may see it, no document of the profile cites it and it was not dismissed for the profile through `POST /api/documentation/plans/{guideline_set}/uncovered/{statement_id}/dismiss`, which `…/restore` undoes. The plan view reports their count, up to 50 of them (capabilities and procedures, then the most connected, first), and the dismissed ones the audience may still see.

#### Scenario: Statement no document cites
- **WHEN** the audience may see a statement that no document of the profile cites
- **THEN** the plan view counts and lists it as uncovered

#### Scenario: Dismissed statement
- **WHEN** a writer dismisses an uncovered statement for a profile
- **THEN** the profile's uncovered count drops by one and later plans are not offered it

#### Scenario: Restored statement
- **WHEN** a writer restores a dismissed statement
- **THEN** it counts as uncovered again and later plans are offered it

### Requirement: Plans place uncovered statements
The system SHALL give each plan up to `max_uncovered` (default 40) of the profile's uncovered statements, those no earlier plan of the profile was offered first, and the opening of each existing document; an approved `update` that lists statements its document does not cite is briefed with those statements and their current text, as long as the audience may still see them.

#### Scenario: More uncovered statements than one plan places
- **WHEN** a profile has 60 uncovered statements, `max_uncovered` is 40 and a plan was offered 40 of them
- **THEN** the next plan is offered the 20 it was not offered first

#### Scenario: Update placing uncovered statements
- **WHEN** a writer approves an update item listing an SSO statement the sign-in document does not cite
- **THEN** the revision is briefed to add that statement, quoting its text

### Requirement: Automatic planning per profile
The system SHALL plan by itself, from the 60-second maintenance sweep, for a profile whose `planning` policy is `propose` or `write` once at least `replan_hint_statements` (default 25) of its uncovered statements were offered to no plan of the profile; under `propose` items wait for approval, and under `write` the sweep approves the plan's proposed items in order, or only those the reviewer approved when plan review is `ai`.

#### Scenario: Propose profile with new knowledge
- **WHEN** 30 statements the audience may see and no document cites are added to a `propose` profile's knowledge base
- **THEN** one plan starts by itself and its items wait for approval

### Requirement: Automatic planning guard rails
The system MUST NOT plan automatically while a plan of the profile runs, while its latest plan still has a proposed item or an approved item whose run has not finished, after its last automatic plan failed until a person plans, or while the planning model's credentials are missing; and MUST NOT start more than `approve_batch` automatic items per sweep or any while the active-run limit is full. An item whose run could not start is left proposed for a person with the reason.

#### Scenario: Write profile within limits
- **WHEN** an automatic plan of a `write` profile proposes three items with `approve_batch` at 2
- **THEN** two runs start in one sweep and the third in a later sweep

### Requirement: Plan review and delivery settings per profile
The system SHALL keep a `plan_review` setting (`person` or `ai`), a `delivery` setting (`people`, `agents` or `auto`), a `delivery_destination` and a `recovery` setting (`person` or `ai`) per profile, saved with the profile, and MUST refuse other texts for the policies and a `delivery_destination` that names no configured destination; a missing or unknown `plan_review` reads as `person`, `delivery` as `people`, `recovery` as `person` and `delivery_destination` as none.

#### Scenario: Existing profile after the upgrade
- **WHEN** a profile saved before these settings existed is read
- **THEN** its plan review is `person`, its delivery is `people`, its recovery is `person` and it has no delivery destination

#### Scenario: Unknown destination
- **WHEN** a writer saves a profile with delivery `auto` and a destination that is not configured
- **THEN** the save is refused naming the destination

### Requirement: AI plan review
The system SHALL, from the 60-second maintenance sweep, have an AI reviewer decide every undecided proposed item of a profile whose `plan_review` is `ai`, out-of-date update items included, approving or dismissing each with a reason the plan view shows. It runs through the documentation planning action: a model call separate from the planner's, with the `plan_review` instructions and a fixed review contract, or a `plan_review` agent task under External agent; one review per profile at a time.

#### Scenario: Reviewer approves one item and dismisses another
- **WHEN** the reviewer approves "Export invoices" and dismisses "Invoice limits" as a duplicate
- **THEN** "Export invoices" starts its run and "Invoice limits" is dismissed, each showing the reviewer's reason
- **AND** a later plan drops "Invoice limits" as dismissed before

#### Scenario: Review that fails
- **WHEN** the review's model call fails, or its decisions leave an item undecided, and the profile's recovery is `person`
- **THEN** its items stay proposed, marked as not reviewed with the reason, and are not reviewed again automatically

#### Scenario: Review that fails under AI recovery
- **WHEN** every review of an `ai`-recovery profile's items fails with `plan_review_retries` at 2
- **THEN** the items are reviewed three times and then stay proposed for a person, showing how often the review failed

### Requirement: AI plan review limits
The system MUST start the runs of items the reviewer approved only within `approve_batch` per sweep and while the active-run limit has room, starting the rest on later sweeps; an approved item stays proposed until its run starts, and a person may still decide an item the reviewer has not.

#### Scenario: More approvals than the batch
- **WHEN** the reviewer approves three items with `approve_batch` at 2
- **THEN** two runs start at once and the third on a later sweep

### Requirement: Automatic delivery
The system SHALL, from the 60-second maintenance sweep, publish once each finished run's revision of an `auto`-delivery profile that passed review and is still current: to the document's recorded destination, or for a document never published to the profile's `delivery_destination`, leaving it internal when there is none. The run records its `delivery` and `delivery_error`.

#### Scenario: Plan-item document delivered
- **WHEN** an approved plan item of an `auto` profile with destination `docs-repo` writes a new document
- **THEN** the next sweep opens a pull request for it in `docs-repo`, which still awaits the repository's merge

#### Scenario: Run finished before the upgrade
- **WHEN** a profile's delivery is set to `auto` after an upgrade
- **THEN** revisions written before the upgrade are not published by the sweep

#### Scenario: Publication that fails under AI recovery
- **WHEN** publishing a reviewed revision fails and the profile's recovery is `ai`
- **THEN** the run shows the error and a later sweep publishes it again, up to `delivery_retries` times

### Requirement: Recovering failed runs
The system SHALL, from the 60-second maintenance sweep, retry each finished run that wrote nothing of an `ai`-recovery profile as a writer's retry would, briefed with the review's notes when the review refused it, within the active-run limit. After `run_retries` automatic retries (default 2) the run is given up with `recovery` `gave_up` and a `recovery_note` giving the last reason; a person's retry starts the count again.

#### Scenario: Refused revision retried with notes
- **WHEN** the review refuses an automatic revision of an `ai`-recovery profile
- **THEN** a later sweep starts a retry briefed with the review's findings, which the document's maintenance entry follows

#### Scenario: Run finished before the upgrade
- **WHEN** a profile's recovery is set to `ai` after an upgrade
- **THEN** runs that wrote nothing before the upgrade are not retried

#### Scenario: Given up after the attempts
- **WHEN** the second automatic retry with `run_retries` at 2 also writes nothing
- **THEN** no further retry starts and the run shows `recovery` `gave_up` with the reason

### Requirement: Planning over several calls
The system SHALL let one plan make up to `max_calls` planning calls (default 1, at most 5) while uncovered statements no plan of the profile was offered remain; each call gets the next batch, the same overview and, as `already_proposed`, the items earlier calls kept, keeps up to `max_items` of its own, and merges an update of a document an earlier call updates into that item. The plan records its items, the statements offered, the dropped counts, the number of calls and their tokens together.

#### Scenario: Backlog larger than one batch
- **WHEN** a profile has 3 uncovered statements, `max_uncovered` is 2 and `max_calls` is 3
- **THEN** the plan makes two calls, the second told what the first proposed, and keeps the items of both

### Requirement: Recovering failed planning
The system SHALL, while a profile's recovery is `ai`, try a failed automatic plan, a failed plan review and a plan item that could not start again on later sweeps, up to `plan_retries`, `plan_review_retries` and `item_start_retries` times respectively (each 0 to 5, default 2), instead of waiting for a person; an item given up on stays proposed for a person, showing why as `given_up`, and no longer holds up automatic planning.

#### Scenario: Failed automatic plan under AI recovery
- **WHEN** every automatic plan of an `ai`-recovery profile fails with `plan_retries` at 2
- **THEN** three plans are made, and the plan view says automatic planning gave up until someone plans

#### Scenario: Item that could not start
- **WHEN** an automatic item of an `ai`-recovery `write` profile cannot start once
- **THEN** it shows the reason and starts on a later sweep

### Requirement: Given-up work stays given up
The system MUST NOT start automatically again work it gave up on, or that a person or the AI reviewer dismissed, until its inputs change or a person acts: automatic plans drop a proposal matching a dismissed item ("dismissed before") or a given-up item ("given up before"), the plan view keeps showing given-up items of earlier plans with the reason, and a dismissed out-of-date update is not proposed again before the document's next revision.

#### Scenario: Reviewer dismissal is not undone by automatic planning
- **WHEN** the AI reviewer dismisses "Export invoices" and a later automatic plan proposes it again
- **THEN** the plan drops it as dismissed before and the reviewer is not asked again

#### Scenario: Given-up run until a person retries
- **WHEN** an item's run gave up and a later automatic plan proposes the same item
- **THEN** the plan drops it as given up before, the item shows `given_up`, and a person's retry of the run clears it

### Requirement: No packaged profiles
The system SHALL ship no writing profile and no profile text: a fresh instance SHALL have no profile until one is saved, and SHALL leave every stored profile, including one seeded by an earlier build, unchanged on start.

#### Scenario: Fresh instance
- **WHEN** the server starts on a data directory with no prompt texts
- **THEN** `list_writing_profiles` returns no profiles

### Requirement: Default profile name without a profile
The system SHALL accept a documentation settings save that keeps the stored default profile name when no profile has that name, and MUST refuse one that changes it to a name no live profile has.

#### Scenario: Destinations before any profile
- **WHEN** an admin on a fresh instance saves a destination and keeps the default `kb-authoring`
- **THEN** the settings are saved

### Requirement: Writing profiles over MCP
The system SHALL advertise `list_writing_profiles`, `get_writing_profile`, `save_writing_profile`, `retire_writing_profile` and `restore_writing_profile` over MCP. Saves, retirements and restores SHALL go through the profile editor's validation, role rules and revision check, and MUST need a real role: writer to save, admin to retire or restore.

#### Scenario: Stale save over MCP
- **WHEN** a writer calls `save_writing_profile` with a `revision` older than the stored profile's
- **THEN** the save is refused as a conflict and nothing is written

#### Scenario: Writer changes the audience over MCP
- **WHEN** a writer calls `save_writing_profile` for an existing profile with a different `audience`
- **THEN** the save is refused for lacking the admin role

### Requirement: Restoring a retired profile
The system SHALL restore a retired profile, given its current `revision`, to the texts each slot held when the profile was retired, leaving retired the slots removed before then, and MUST refuse a profile that is not retired.

#### Scenario: Template removed before retirement
- **WHEN** an admin removes the `reference` template of profile `help`, retires `help` and then restores it
- **THEN** `help` has its other templates back and `reference` stays retired

### Requirement: Automatic delivery within the profile's destinations
The system MUST refuse a profile save whose `delivery_destination` is not among the profile's `destinations` when the profile names any.

#### Scenario: Automatic delivery outside the named destinations
- **WHEN** an admin saves a profile with destinations `staff-wiki` and delivery destination `docs`
- **THEN** the save is refused and nothing is written

### Requirement: Restart limit
The system SHALL count, for each documentation run, the server starts that found it started but unfinished. A run cut off more often than `restart_retries` (document generation limits, default 2) SHALL fail with an error saying how many restarts interrupted it, instead of being admitted again.

#### Scenario: Interrupted too often
- **WHEN** the server starts and finds a started run already cut off by restarts more often than the limit
- **THEN** the run reports `status` `failed` with an error naming the restarts

### Requirement: Dismissals across keys and titles
The system SHALL treat a dismissed or given-up out-of-date document and a plan update of the same document revision as the same proposal. It SHALL drop a proposed create without a concept anchor as "dismissed before" or "given up before" when a dismissed or given-up create of the same document type, also without an anchor, drew on at least half of its statements.

#### Scenario: Dismissed out-of-date document
- **WHEN** a writer dismisses an out-of-date document and a later plan proposes an update of the same revision
- **THEN** the update is dropped as "dismissed before"

#### Scenario: Reworded proposal
- **WHEN** a later plan proposes a dismissed unanchored create again under another title, drawing on the same statements
- **THEN** it is dropped as "dismissed before"

### Requirement: Delivery names the revision over MCP
`deliver_document(document_id, destination, expected_revision)` SHALL require `expected_revision`, a revision number from 1, as the HTTP delivery route does, so an agent publishes the revision it read.

#### Scenario: Revision left out
- **WHEN** an agent calls `deliver_document` without `expected_revision`
- **THEN** the call is refused before anything is published

### Requirement: Documentation workspace over MCP
The system SHALL advertise to readers `list_documentation(kind)`, listing `documents`, `runs`, `destinations`, the `options` a run may use or the `maintenance` feed, and `get_document_history(document_id, revision?, diff?)`, listing a document's revisions, reading one, or diffing it against the revision it was revised from.

#### Scenario: Diff of a revision
- **WHEN** a reader agent asks for revision 3 of a document with `diff`
- **THEN** it gets the lines added and removed against the revision 3 was revised from

### Requirement: Documentation plan decisions over MCP
The system SHALL advertise `decide_documentation_plan(request)` to real writers and admins, approving plan items (each starting its run, an item that cannot start reporting why), dismissing an item, dismissing or restoring an uncovered statement and dismissing an out-of-date document, recorded as the caller's. `retry_documentation(run_id? | item_id?, with_review_notes?)` SHALL retry a run or a plan item's run that wrote nothing.

#### Scenario: Approving items over MCP
- **WHEN** a writer agent approves two plan items and one cannot start
- **THEN** the other starts its run and the answer gives the first one's reason

### Requirement: Concept links in a document body
The system SHALL accept `[[Name]]` and `[[Name|text shown]]` in a document body as a link to a concept, outside code spans and code blocks. At submission each name SHALL be matched, ignoring case, against the names and aliases of concepts the document's audience may see, and the name as written SHALL be stored with the revision beside the concept it matched.

#### Scenario: A link by an alias
- **WHEN** a document body holds `[[invoices]]` and the concept Invoice has the alias "invoices"
- **THEN** the revision stores the link with the name `invoices` and the Invoice concept's id

### Requirement: Unmatched concept links are not refused
A concept link whose name matches no concept the audience may see, or more than one, MUST NOT refuse the document: it SHALL read as its text, and the run SHALL name it.

#### Scenario: A name that matches nothing
- **WHEN** a document body holds `[[Ledgr]]` and no concept the audience may see has that name
- **THEN** the document is recorded, the link reads as "Ledgr", and the run lists `Ledgr` under `unmatched_concept_links` in its summary

### Requirement: Flow preview for documentation runs
The system SHALL offer documentation runs, and no other loop, a read `preview_flow(start, stop?)` that returns the flow drawn from the statement `start`: its numbered steps, each step's arrows, side outcomes and conditions with statement ids and text, `truncated` when a limit cut it short, and `missing` for a `start` or `stop` that does not exist or that the document's audience may not see. Every statement it returns SHALL count as read, so the document may cite it.

#### Scenario: Previewing a chain
- **WHEN** a writer previews the statement "A member requests a workspace export." and two statements follow it over `proceeds` links
- **THEN** the preview holds three steps with their statement ids, and the document may cite all three

#### Scenario: A start the audience may not see
- **WHEN** a writer for an external audience previews a statement that audience may not see
- **THEN** the preview holds no steps and names the statement under `missing`

### Requirement: Flows are submitted beside the body
The system SHALL accept `flows` with a submitted document, each `{name, title, start, stop}`, and SHALL place a flow where the body holds a fenced block with the info string `flow` whose only content is the flow's name. The server SHALL draw each flow from the stored links inside the document's audience, so the body carries no statement ids. On a revision the `flows` submitted SHALL replace the document's stored flows.

#### Scenario: A placed flow
- **WHEN** a writer submits a flow named `export-steps` starting at a statement that leads to two more, and the body holds a `flow` block with `export-steps`
- **THEN** the document is recorded with that flow drawn as three steps

#### Scenario: Revising without the flow
- **WHEN** a writer revises that document with a body that places no flow and submits no `flows`
- **THEN** the new revision holds no flow

### Requirement: How a flow is drawn
The system SHALL draw a flow from its start statement by following stored links breadth-first in stored order, reading no statement text. `proceeds` and `next` SHALL lead to the next step, `contains` (event to event, procedure to action) to a step that is part of its parent, `triggers` to a step that starts a separate process, `on-success` and `on-failure` to a branch named so, and `fallback-to` to an alternative named "otherwise".

#### Scenario: A chain
- **WHEN** statement A proceeds to B and B proceeds to C
- **THEN** the flow from A draws three steps

#### Scenario: A separate process
- **WHEN** a step triggers the statement "The billing worker sends the invoice email."
- **THEN** that statement is a step whose arrow says it starts a separate process

### Requirement: Results, joins, stops and conditions in a flow
An `establishes` link SHALL put its target at the side of its step as a result, and a statement that leads nowhere SHALL be drawn at the side when its step also continues elsewhere. A link's condition SHALL be written on its arrow in words. A statement reached again SHALL be drawn once, the later arrow naming the step it joins. The walk SHALL NOT continue past a `stop` statement, and a link whose target or condition the audience may not see SHALL be left out.

#### Scenario: A loop
- **WHEN** A proceeds to B and B proceeds back to A
- **THEN** the flow from A draws two steps and B's arrow joins step 1

#### Scenario: A result
- **WHEN** a step establishes the state "The export file is available for seven days."
- **THEN** that state is drawn at the side of the step as its result and nothing is drawn from it

#### Scenario: A stop
- **WHEN** A proceeds to B, B proceeds to C and the flow is drawn from A with `stop` holding B
- **THEN** the flow draws A and B only

### Requirement: Flow limits
A drawing SHALL hold at most 12 steps and 4 side outcomes per step, and the walk SHALL visit at most 60 statements. Side outcomes beyond the fourth SHALL be counted, not drawn. Where a step or visit limit cuts the walk, the drawing SHALL be marked truncated, the step where it happened SHALL say the flow continues and name up to three of the statements left out, and the rendered flow SHALL say that it continues.

#### Scenario: A chain of fifteen statements
- **WHEN** a flow is drawn from the first of fifteen statements that each proceed to the next
- **THEN** it draws twelve steps, is marked truncated, and step 12 names the thirteenth statement as where it continues

### Requirement: Flow refusals
The system MUST refuse a submission, naming every problem with its flows in one refusal, when the body places a flow that `flows` does not hold, a flow is never placed, a flow's name is not lowercase letters, digits and hyphens, two flows share a name, a `start` or `stop` does not exist or the audience may not see it, or a drawing holds fewer than three statements.

#### Scenario: Two problems at once
- **WHEN** a submission's body places `refund-steps`, which `flows` does not hold, and `flows` holds `export-steps`, which the body does not place
- **THEN** one refusal names both, and it counts as one refused attempt

#### Scenario: A flow of two statements
- **WHEN** a submitted flow draws only its start and one more statement
- **THEN** the submission is refused saying the flow draws fewer than three statements

### Requirement: Links and flows are stored with the revision
The system SHALL store with each document revision its resolved concept links and each placed flow's definition and drawing, SHALL add every statement a placed flow draws, condition statements included, to the revision's cited statements, and SHALL return them as `concept_links` and `flows` on `get_generated_document` and on a revision read. Documentation archives SHALL carry them.

#### Scenario: Flow statements are cited
- **WHEN** a writer cites one statement and places a flow that draws three others
- **THEN** the revision cites all four

### Requirement: A refused draft keeps its links and flows
A run whose document was refused SHALL keep the draft's concept links and flows and return them as `draft_concept_links` and `draft_flows`.

#### Scenario: A refused draft
- **WHEN** the review refuses a document that places a flow
- **THEN** `get_documentation_run` returns the refused draft with that flow under `draft_flows`

### Requirement: The reviewer sees placed flows
The system SHALL give the document reviewer, for each flow the body places, its title and its steps, side outcomes and conditions as text, and SHALL tell it that concept links, flow placements and image placeholders are permitted body syntax, not placeholders left in.

#### Scenario: Reviewing a page with a flow
- **WHEN** a document that places the flow "From request to download" is reviewed
- **THEN** the reviewer's message lists that flow's steps as text

### Requirement: Rendering concept links and flows
The system SHALL render a document's `body_html` from the links and flows stored with the shown revision: a concept link leads to the document anchored on that concept in the same profile, preferring the same template, and reads as its text when there is none or when it names the document's own concept; a placed flow renders as a captioned figure of its stored drawing. A `flow` block naming no stored flow SHALL render as plain text.

#### Scenario: A link to another page
- **WHEN** a reader opens a document whose body links `[[Invoice]]` and the profile holds a document anchored on Invoice
- **THEN** "Invoice" is a link that opens that document

#### Scenario: A concept without a page
- **WHEN** the body links `[[Workspace]]` and the profile holds no document anchored on Workspace
- **THEN** "Workspace" is shown as text

### Requirement: A flow goes out of date with its links
The system SHALL report a document as `out_of_date` when the step links leaving the statements a placed flow draws, or their conditions, differ from those stored with the drawing. Each difference SHALL be listed under `stale.flow_changes` with the flow's name and title, `change` (`step_added`, `step_removed` or `condition_changed`), the link type and the text of the statements at both ends as the document's audience may read them.

#### Scenario: A step is added
- **WHEN** a statement drawn in a document's flow gets a new `proceeds` link after the document was written
- **THEN** the document reports `stale.status` `out_of_date` with a `step_added` change naming the flow

#### Scenario: A condition changes
- **WHEN** the condition on a link between two drawn steps is replaced
- **THEN** the document reports a `condition_changed` change for that link

### Requirement: Bringing a changed flow current
A revision with `update_sources` of a document whose flow changed SHALL be briefed with each change in the flow, by statement text, and told to preview the flow and submit it again so it is redrawn.

#### Scenario: Revising after a step was removed
- **WHEN** a writer revises with `update_sources` a document whose flow lost a step link
- **THEN** the run's brief names the flow and says which step no longer leads to which

### Requirement: Image placeholders
The system SHALL accept `![description](image-wanted)` in a document body as a mark where a picture would help. It is not media: it needs no media id and is not checked against offered media. A submission MUST be refused when a placeholder's description has fewer than three words, in the same refusal as any flow problem. The rendered document SHALL show the placeholder as a marked note with its description.

#### Scenario: A placeholder with a description
- **WHEN** a body holds `![The export dialog with CSV selected](image-wanted)`
- **THEN** the document is recorded and the page shows a note saying which picture is wanted

#### Scenario: A vague placeholder
- **WHEN** a body holds `![Dialog](image-wanted)`
- **THEN** the submission is refused asking for a description of at least three words

### Requirement: Opening brief for a document about a concept
The system SHALL, for a run anchored on a concept, add to the writer's opening brief the concept's preferred name, up to 15 statements where flows start among the concept's statements (largest drawing first), up to 20 related concepts from its direct links, up to 20 more specific concepts with their statement counts, and up to 10 concepts most often named in the same statements. Related and more specific concepts SHALL be empty for an audience that may not see concept relations.

#### Scenario: Where a flow starts
- **WHEN** a run is anchored on Workspace export and one of its statements leads over step links to four others, with no step link into it from another of the concept's statements
- **THEN** the brief lists that statement under where flows start, with five statements

### Requirement: The brief names pages that exist
The opening brief SHALL list, for the related, more specific and often-named-together concepts that already have a document in the profile whose cited statements the audience may all see, that document's title and opening paragraph, and tell the writer to link to it. The brief SHALL say that each listed statement belongs in the document unless it is off-topic or the template asks for a summary.

#### Scenario: A page that exists
- **WHEN** the anchor concept is related to Invoice and the profile holds a document about Invoice
- **THEN** the brief lists that document's title and how it opens

### Requirement: A revising writer is given the earlier document
The system SHALL give a writer that revises a saved document its current text, its current flows with their definitions and drawings, and the ids of the statements it cites. A writer that retries a refused run with the review's notes SHALL be given the refused draft's text and flows with those notes.

#### Scenario: Revising a page with a flow
- **WHEN** a writer revises a document that places one flow and cites twelve statements
- **THEN** its brief holds the document's text, that flow's definition and steps, and the twelve statement ids

### Requirement: Concept links and flows are not delivered to GitHub
The system MUST refuse to deliver to GitHub a document whose body holds a concept link or a flow placement, naming which it holds.

#### Scenario: Delivering a page with a flow
- **WHEN** a writer publishes a document whose body places a flow
- **THEN** delivery is refused saying only Mycelium renders flow placements, and nothing is sent to GitHub

### Requirement: Static site command
The system SHALL provide `mycelium docs-site --profile <name> --out <dir>` with optional `--title`, `--feedback-url` and `--data-dir`, which writes the profile's current documents as a static site read through the audience the profile writes for, prints what the export revealed and how many files it wrote, and migrates nothing. The site SHALL load nothing from elsewhere and be readable from `file://`. Without `--title` the site is named after the profile, made readable.

#### Scenario: Exporting a profile
- **WHEN** an operator runs `mycelium docs-site --profile developer-reference --out site` on an instance whose profile holds three documents
- **THEN** `site/` holds `index.html`, one page per document, the stylesheet, the script, the search index, `images-wanted.html` and `site-report.html`

#### Scenario: Default title
- **WHEN** the command runs without `--title` for the profile `developer-reference`
- **THEN** the site is titled "Developer reference"

### Requirement: Static site refusals
The system MUST write nothing and say why when the output directory exists and is not an empty directory, the profile does not exist, the profile's audience was retired, the data directory lacks one of the instance's databases, the feedback address does not start with `http:`, `https:` or `mailto:`, or a document's template name or slug is empty, starts with a dot, or holds a path separator or a control character.

#### Scenario: Output directory in use
- **WHEN** the command is given an output directory that holds a file
- **THEN** it exits with an error asking for a new or empty directory and writes nothing

#### Scenario: Unsafe template name
- **WHEN** a document of the profile has the template name `../outside`
- **THEN** no site is written and the refusal names the document and its template name

#### Scenario: Feedback address
- **WHEN** the command is given `--feedback-url javascript:alert(1)`
- **THEN** no site is written and the refusal says the address must start with `http:`, `https:` or `mailto:`

### Requirement: Site pages
The system SHALL write each exported document to `<template>/<slug>.html` holding, in order: a breadcrumb from the home page down the concept's parents; the title; the concept's other names as "Also called"; the lead; a contents list of the section headings; a context block of the concept's direct relations, containment and kind first, at most 12; the sections; the cited statements folded as sources; and the date the revision was written. Placed media SHALL be copied to `media/`.

#### Scenario: A page about a concept
- **WHEN** the document "Workspace export" is anchored on a concept that is part of Workspace and has the other name "data export"
- **THEN** its page has the breadcrumb Home, Workspace, Workspace export, the line "Also called: data export", and a context block listing Workspace under "Part of"

#### Scenario: A placed screenshot
- **WHEN** a document places media `med_0123456789ab`, a PNG its audience may see
- **THEN** the site holds `media/med_0123456789ab.png` and the page shows it

### Requirement: Language of exported pages and links
Each page SHALL declare its document's locale, falling back to the profile locale and then English. Concept links in the body, breadcrumb and context SHALL prefer the current locale, then the current template.

#### Scenario: A Dutch page in a multilingual site
- **WHEN** a Dutch page links to a concept documented in English and Dutch and one documented only in English
- **THEN** the page declares its Dutch locale and links to the Dutch version of the first concept and the English version of the second

### Requirement: Site feedback link
When a feedback address is given, every written and generated page SHALL carry a "Report a problem with this page" link to it, with `{title}` and `{page}` replaced, URL-encoded, by the page's title and its path within the site. Without one there SHALL be no such link.

#### Scenario: Feedback link
- **WHEN** the site is built with the feedback address `mailto:docs@example.com?subject={title}`
- **THEN** the page "Workspace export" links to `mailto:docs@example.com?subject=Workspace%20export`

### Requirement: Automatic concept links in the site
The system SHALL, in the exported site, link the names and aliases of concepts named by the statements a page cites, without the writer marking them: each concept once in the lead and once in each section, at its first occurrence, as whole words. A name SHALL NOT be linked inside code, headings, links, table headers, flows or image placeholders, and the page's own concept SHALL NOT be linked.

#### Scenario: A name in prose
- **WHEN** a page about Workspace export cites a statement naming Invoice and its lead says "An invoice is exported as CSV."
- **THEN** "invoice" in the lead links to the Invoice page

### Requirement: Generated pages for concepts without a written page
A linked concept with no written page in the export SHALL get a generated page at `concept/<slug>.html` that says it is not written yet and shows the concept's name, other names, up to 100 statements naming it with the first 10 unfolded, and the written pages that link to it, with the concept's description and relations where the audience may see them. A link to a generated page SHALL be marked as not written yet.

#### Scenario: A concept without a written page
- **WHEN** two pages link to the concept Ledger sync and the profile holds no document about it
- **THEN** the site holds `concept/ledger-sync.html`, which lists both pages under "Linked from"

### Requirement: Site home page and sidebar
The system SHALL write `index.html` listing the written pages as a tree under their parent concepts, each with the first sentence of its lead, followed by the generated pages under "Not written yet", and SHALL put the same tree on every page as a sidebar that marks the current page. For an audience that may not see concept relations the pages SHALL form one flat group.

#### Scenario: Grouped pages
- **WHEN** the profile holds pages about Workspace and about Workspace export, which is part of Workspace
- **THEN** the home page lists Workspace export under Workspace

#### Scenario: External audience
- **WHEN** the site is built for an external audience
- **THEN** the home page lists every page in one group and no page has a context block

### Requirement: Site search
The system SHALL write a search index with the site and put a search box on every page that searches, in the browser and without a network request, the titles, other names, headings and text of written pages and the names and descriptions of generated pages. Results SHALL be ordered by how well they match: a match in a title or name above a match in text, and a whole word above the start of a word. Among results that match equally well, a written page SHALL rank above a generated one.

#### Scenario: Finding a page by another name
- **WHEN** a reader types "data export" and the page Workspace export is also called "data export"
- **THEN** Workspace export is the first result and the result names the other name it was found by

### Requirement: Search corrects a query that finds nothing
A query that finds nothing SHALL be answered with the results for a corrected spelling, or with close names, when there are any, and the status SHALL say which query the results are for.

#### Scenario: A misspelled word
- **WHEN** a reader types "invioce" and pages mention "invoice"
- **THEN** the results are those for "invoice", and the status says which word was searched

### Requirement: The site stays inside the profile's audience
The system MUST read everything the site shows through the profile's audience, so nothing that audience may not see is written, and MUST leave out, naming the document and the reason, a document that cites a statement, places a flow drawing a statement, or places media that the audience can no longer see, and a document whose template name is one of the site's own file or directory names. Links SHALL lead only to files of the same export.

#### Scenario: A cited statement left the audience
- **WHEN** a statement a document cites is relabelled so the profile's audience may no longer see it
- **THEN** the export has no page for that document and names it as left out with the statement's id

#### Scenario: Media the audience may not see
- **WHEN** a document places an image the profile's external audience may not see
- **THEN** the document is left out and no media file is written

### Requirement: Images-wanted list and site report
The system SHALL write `images-wanted.html`, listing every image placeholder with its page, section and description, and `site-report.html`, listing the linked concepts without a written page with how many pages link to each, the number of images wanted, the documents left out and why, the flows a limit cut short, and the concept links writers wrote that matched no concept. The command SHALL print the same findings.

#### Scenario: A report with findings
- **WHEN** an export leaves out one document and one page holds an image placeholder
- **THEN** `site-report.html` names the document with its reason and says one image is wanted

#### Scenario: Nothing to report
- **WHEN** an export has no generated pages, placeholders, left-out documents, cut flows or unmatched links
- **THEN** each section of the report says "None."

### Requirement: Site download
The system SHALL serve the same files as one zip from `GET /api/documentation/sites/{guideline_set}`, with optional `title` and `feedback_url`, to a real admin only, answering 400 with the reason when the site is refused. The site SHALL be built on request and not kept. The web app SHALL offer it as "Download as a website" on the profile in Settings, with a site name and a feedback address.

#### Scenario: An admin downloads the site
- **WHEN** an admin requests `GET /api/documentation/sites/developer-reference?title=Product%20reference`
- **THEN** the response is a zip named `developer-reference-site.zip` holding `index.html` and the pages, titled "Product reference"

#### Scenario: A writer asks
- **WHEN** a writer requests the same address
- **THEN** the request is refused with 403

#### Scenario: A bad feedback address
- **WHEN** an admin requests the site with `feedback_url=ftp://files.example.com`
- **THEN** the response is 400 with the reason

### Requirement: Publication is one-way
The system SHALL treat its own revision as the only source of a document's text: a revision always starts from the revision stored in Mycelium, and nothing is read back from GitHub into a document. Publication SHALL write the selected revision over whatever the file holds, on the open pull request branch or, when no pull request is open, in a new pull request from the base branch, including text someone changed on GitHub by hand.

#### Scenario: Reviewer edited the PR branch
- **WHEN** someone commits a change to `docs/exporting-invoices.md` on the document's open pull request branch and a writer publishes the next revision
- **THEN** the file on that branch holds the revision's text and the reviewer's change is gone from it

#### Scenario: File edited on the base branch after merge
- **WHEN** the pull request was merged, someone edits the file on the base branch, and a writer revises and publishes the document
- **THEN** the revision starts from the text in Mycelium, and a new pull request replaces the file with it

### Requirement: Publication keeps a deleted file deleted and makes no empty commit
Publication MUST be refused when the file was deleted in the open pull request, and SHALL make no commit when the file on the open pull request branch already holds the revision's text.

#### Scenario: File deleted in the open pull request
- **WHEN** someone deletes the file on the open pull request branch and a writer publishes
- **THEN** publication is refused asking to restore the file there or close the pull request

#### Scenario: Publishing the same revision again
- **WHEN** a writer publishes a revision whose text the open pull request branch already holds
- **THEN** no commit is made and the result names the same pull request

### Requirement: Documentation request identity
Generation and revision requests SHALL accept an optional caller-scoped request ID. Repeating the same request SHALL return the admitted run, and changing its inputs under that ID SHALL fail. Each failed or refused run SHALL have at most one new replacement, including when a person and maintenance request a retry together.

#### Scenario: An external request loses its response
- **WHEN** a caller repeats a request with the same ID after its task was queued
- **THEN** the existing run and task are returned without queuing a second writer

#### Scenario: A writer changes to external generation
- **WHEN** a previously failed provider run is retried after external writing is selected
- **THEN** the retry queues an external task with the configured review policy

### Requirement: Translations retain their own revisions and source
Writers SHALL be able to translate a specific revision into another locale under the same article, profile and template. Each locale has its own document ID, history and media. A document SHALL keep its locale when the profile default changes.

#### Scenario: Discovering missing locales
- **WHEN** an agent lists an English article and its Dutch translation with requested locales `en-GB`, `nl-NL` and `fr`
- **THEN** both documents have the same group ID and report only `fr` as missing
- **AND** creating another `nl-NL` translation of the article is refused

#### Scenario: Source loses visibility during writing or review
- **WHEN** the source is no longer visible to the audience when an external writer or reviewer submits
- **THEN** the submission returns a failed status with a reason and the run closes without saving a translation

#### Scenario: Source advances after translation
- **WHEN** a Dutch translation based on English revision 1 exists and English revision 2 is saved
- **THEN** the translation is flagged for review and its text stays unchanged
- **AND** after a writer updates it from English revision 2, its previous revision still points to English revision 1

### Requirement: Agents can report the live revision per document
A writer or admin SHALL be able to record a confirmed external deployment with `record_document_publication` using an existing revision of that document and an absolute HTTP or HTTPS URL without credentials. A report SHALL neither visit the URL nor deploy anything. Readers can retrieve the reported URL, revision and audience in document details and listings.

#### Scenario: Languages are deployed separately
- **WHEN** English and Dutch revision 1 are live at different URLs and English revision 2 is merged on GitHub
- **THEN** both reports still identify revision 1
- **AND** recording the deployment of English revision 2 leaves the Dutch report unchanged

#### Scenario: Withdrawal and delayed retries
- **WHEN** a writer withdraws a report with its current publication version and null URL and revision
- **THEN** the document has no reported live link
- **AND** a delayed update using the old publication version cannot restore the link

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

### Requirement: Configurable site destinations
An administrator SHALL be able to configure named site destinations in Documentation settings with an external profile, site source, public address, provider, connection, bucket, region, optional prefix and optional AWS CloudFront distribution. A new instance MUST have none. Saving settings MUST NOT publish or require a GitHub connection.

#### Scenario: Another operator changes settings
- **WHEN** an administrator saves a stale settings revision
- **THEN** the save is refused and the newer destinations remain

#### Scenario: Choose a connection
- **WHEN** an administrator chooses an S3-compatible service
- **THEN** only operator-configured connections are available and no secret is saved in site settings

### Requirement: Prepare a public site
The system SHALL build a public site from an external profile or accept a static package containing explicit media references. It MUST refuse a release when a required item is unavailable, hidden, mismatched or changed since approval.

#### Scenario: A recording was replaced
- **WHEN** a package pins a previous version of a recording
- **THEN** the release fails before any upload

#### Scenario: Public rendering
- **WHEN** an administrator prepares a native site
- **THEN** the site omits editorial reports and source references

### Requirement: Explicit deployment
Only an administrator SHALL be able to upload a site, after inspecting a release plan. The system MUST reject a changed plan and MUST NOT publish from quarantine. Uploads SHALL replace the selected files, remove only previously managed obsolete mutable files and retain fingerprinted assets. A successful upload records a receipt without asserting that any document was verified live.

#### Scenario: Review goes stale
- **WHEN** the settings, previous release or planned content changes after inspection
- **THEN** the administrator must review the release again before upload

#### Scenario: First deployment to a populated bucket
- **WHEN** the first release completes
- **THEN** files outside the release remain untouched and the upload receipt is shown

### Requirement: Optional website builders and independent destinations
A website SHALL share a writing profile and builder across its named destinations. Each destination SHALL have its own public URL, storage and optional CloudFront settings. The system MUST allow direct publishing to a single destination with no prerequisite release to another one. The built-in renderer and custom package path MUST remain available without a worker.

#### Scenario: Publish to the only destination
- **WHEN** an administrator configures a website with only its production destination
- **THEN** the administrator can review and confirm that upload without creating another destination

#### Scenario: Add a second destination
- **WHEN** an administrator adds another destination to the same website
- **THEN** the website settings are shared while upload plans, managed storage and target URLs are independent

### Requirement: Integrated Astro build and preview
When enabled, the server SHALL retrieve one commit from a connected GitHub project, validate the selected reviewed documents and translations, load approved media and build for the selected public URL. Repository code MUST run outside the server in an isolated offline worker without the server's credentials. The system MUST require a separately confirmed reviewed build before upload and record its commit.

#### Scenario: Preview before uploading
- **WHEN** an administrator chooses Build and review for an Astro destination
- **THEN** the administrator can inspect the resolved commit, file changes and a sandboxed page preview and download the complete site without uploading anything to hosting

#### Scenario: Publish after the selected branch moves
- **WHEN** the administrator confirms the current valid preview after the branch has advanced
- **THEN** the server rechecks the approved inputs and uploads the reviewed build without fetching a second commit

#### Scenario: A build becomes invalid
- **WHEN** another administrator tries to use the preview, the build has expired, a pinned input loses approval, or the destination settings change
- **THEN** confirmation fails before any file is uploaded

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

### Requirement: Approval of website build inputs
The system MUST refuse a build when one of its documents or media items is unreviewed, out of date or not approved for the audience. It MUST refuse to publish a reviewed build once a document, page or caption it shows has changed.

#### Scenario: An article was never reviewed
- **WHEN** an administrator builds a website that would show an unreviewed document
- **THEN** the build stops and names the document

#### Scenario: A document changes after the review
- **WHEN** a document in a reviewed build gets a newer revision, or its page or a caption it shows changes, before the administrator confirms
- **THEN** confirmation fails before any file is uploaded

### Requirement: Website deployment progress
The initiating administrator SHALL be able to check the stage, elapsed time, applicable time limits and outcome of a build or a confirmed publication. Progress checks MUST NOT repeat a build or publication. The interface SHALL distinguish a lost status connection from a reported failure.

#### Scenario: An optional build host starts on demand
- **WHEN** a configured private build host needs to start
- **THEN** the administrator can follow bounded startup, installation, offline tests and build stages
- **AND** if the worker fails or times out the administrator sees the failed stage without repository logs

#### Scenario: Check an upload after a disconnection
- **WHEN** a browser reconnects with a known publication ID
- **THEN** the initiating administrator can resume checks for that publication without sending another upload
- **AND** the transfer counters cover only acknowledged writes against the planned uploads
- **AND** success requires a receipt even if all files have transferred

### Requirement: Incremental website uploads and recovery
The system SHALL compare the entire reviewed output with the acknowledged writes for the exact storage location. It SHALL show transfer size, reuse, retained assets and cache refresh paths before confirmation. It MUST NOT skip approval checks for unchanged files. An administrator MAY request a full upload for a single release after a restore.

#### Scenario: An article changes and a recording stays the same
- **WHEN** only an article changes after a successful upload
- **THEN** the server uploads the changed article and reuses the recording
- **AND** if path refresh is configured for directory indexes, CloudFront receives the affected page and its viewer aliases

#### Scenario: The build is unchanged
- **WHEN** a previously completed release matches the new output and there is no pending cache refresh
- **THEN** the server makes no hosting changes and keeps the previous receipt

#### Scenario: A cache refresh fails
- **WHEN** all writes succeeded but the cache refresh failed
- **THEN** the next review shows the outstanding refresh and reuses the acknowledged files

#### Scenario: An operator recovers the site
- **WHEN** the administrator requests a full upload after an external restore
- **THEN** the plan includes all files and requires a new confirmation while retaining the same restrictions on removal

#### Scenario: An asset leaves the release
- **WHEN** the new build no longer includes a fingerprinted asset
- **THEN** Mycelium retains the public object and records its path and retirement date separately from the active release
