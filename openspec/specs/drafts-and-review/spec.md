# drafts-and-review Specification

## Purpose
Drafts hold proposed knowledge changes as queued substrate operations, kept off the live knowledge until they are reviewed and applied. This capability covers how drafts are filled, submitted, assessed by the internal reviewer, corrected, approved, rejected and applied, and the evidence and receipts that make each step checkable.

## Requirements

### Requirement: Draft lifecycle states
The system SHALL derive a draft's `status` from its lifecycle timestamps and recorded decision: `open` (not submitted, not decided), `submitted` (submitted, not decided), and the terminal states `approved`, `rejected` and `withdrawn`. Draft ids SHALL have the form `drf_` followed by 12 hexadecimal characters, and operation references the form `op_` followed by 12 hexadecimal characters.

#### Scenario: A submitted draft is approved
- **WHEN** a draft is created, submitted and then approved by a curator
- **THEN** its status reads `open`, then `submitted`, then `approved`
- **AND** no operation can be added, revised or removed once it is `approved`

### Requirement: Drafter writes are queued onto a draft
The system SHALL queue every call a drafter makes to a substrate mutation tool (a tool whose name starts with `upsert_`, `add_`, `delete_`, `remove_`, `replace_`, `patch_`, `rename_`, `move_` or `merge_`) onto a draft instead of writing live knowledge, and SHALL answer with a receipt carrying `draft_id`, `seq`, `operation_ref`, `queued` (the tool name) and `revision`.

#### Scenario: A drafter upserts a statement
- **WHEN** a drafter calls `upsert_statement` with the text "An invoice export can be scheduled weekly"
- **THEN** the live knowledge base is unchanged
- **AND** the response is a receipt naming the draft, the operation's `seq` and `operation_ref`, `queued: "upsert_statement"` and the draft's new revision

### Requirement: One open auto-draft per drafter session
The system SHALL route a drafter's write without an explicit `draft_id` to that drafter's open draft for the current MCP session, or, when the call carries no session id, for the key `actor:<principal id>`, creating the draft when none is open. The lookup SHALL match the creator as well as the session key, so presenting another principal's session id never reaches that principal's draft.

#### Scenario: Two writes in one session
- **WHEN** a drafter makes two mutation calls in the same session
- **THEN** both operations are queued on the same open draft

#### Scenario: Reused session id
- **WHEN** a second drafter presents the first drafter's session id on a write
- **THEN** the write is queued on a draft created by the second drafter, not on the first drafter's draft

### Requirement: Explicit draft targeting
The system SHALL accept an optional `draft_id` on every substrate mutation tool, queue the call onto that draft instead of executing it, and refuse the call when the draft does not exist, is not `open`, or belongs to another user and the caller is not a real writer or admin.

#### Scenario: Writer adds to an existing open draft
- **WHEN** a writer calls `add_links` with the `draft_id` of an open draft
- **THEN** the links are queued on that draft and not written live

#### Scenario: Target draft already submitted
- **WHEN** a caller passes the `draft_id` of a submitted draft to `upsert_entity`
- **THEN** the call is refused with an error saying only open drafts accept new ops

### Requirement: Listing queued operations of a draft
The system SHALL let `list_statements`, `list_entities`, `list_link_types`, `list_entity_link_types` and `list_statement_kinds`, when called with a `draft_id`, return that draft's queued operations of the matching kind (`upsert_statement`, `upsert_entity`, `upsert_link_type`, `upsert_entity_link_type`, `upsert_statement_kind` respectively), each as its payload plus `_seq` and `_kind` markers.

#### Scenario: Listing a draft's queued statements
- **WHEN** a caller calls `list_statements` with the id of a draft holding two queued `upsert_statement` operations
- **THEN** the result holds those two payloads, each with its `_seq` and `_kind: "upsert_statement"`

### Requirement: Draft revision counter
The system SHALL keep a per-draft integer `revision` that increases whenever an operation is added, its payload changes, or it is removed, and whenever the draft's review evidence, an operation's evidence, or the draft's source metadata changes. Calls that accept `expected_revision` SHALL refuse with a conflict when it does not equal the current revision.

#### Scenario: Stale expected revision
- **WHEN** a curator revises an operation with `expected_revision` 3 while the draft is at revision 4
- **THEN** the call is refused with a conflict naming both revisions and the operation is unchanged

### Requirement: Draft inspection
The system SHALL return a draft and its operations in `seq` order from one consistent snapshot through `get_draft(draft_id)` (any caller with read access) and `GET /api/drafts/{id}`. Each operation SHALL carry `operation_ref`, `seq`, `kind`, `payload`, `provenance` and `evidence`; the draft SHALL carry `review_evidence`, `review_assessment`, `revision`, `source`, lifecycle fields and `decisions`. `get_draft` SHALL also return `missing`: `[]`, or `[draft_id]` when no draft has that id.

#### Scenario: Unknown draft id
- **WHEN** a caller calls `get_draft` with an id no draft carries
- **THEN** the result is `{id, missing: [id]}` instead of an error
- **AND** `GET /api/drafts/{id}` answers 404 for the same id

### Requirement: Draft listing
The system SHALL list drafts newest first: `list_my_drafts` returns the caller's own drafts in full; `list_drafts(status, created_by, label, application)` returns every creator's drafts to an identified real writer or admin only, and `GET /api/drafts` every draft, each with `op_count` and an assessment summary (`run_id`, `status`, `label`, `application`, `stale`) and without review evidence. Status filters are `all`, `open`, `submitted`, `approved`, `rejected` and `withdrawn`.

#### Scenario: Drafter tries to list the queue
- **WHEN** a drafter calls `list_drafts`
- **THEN** the call is refused because it requires the real writer role

#### Scenario: Invalid status filter
- **WHEN** a caller requests `GET /api/drafts?status=pending`
- **THEN** the response is 400 naming the allowed status values

### Requirement: Filtering drafts by review
The system SHALL keep only drafts whose latest assessment has the given `label` or `application` outcome when `list_drafts` or `GET /api/drafts` is given `label` or `application`.

#### Scenario: Drafts the reviewer rejected
- **WHEN** a writer calls `list_drafts(status="rejected", application="rejected")`
- **THEN** only drafts the automatic reviewer rejected are listed, not ones a person rejected

### Requirement: Draft ownership
The system SHALL allow only a draft's creator, or a real writer or admin, to submit it, withdraw it, discard its operations or queue operations onto it by `draft_id`.

#### Scenario: Drafter changes another user's draft
- **WHEN** a drafter calls `discard_draft_op` on a draft another user created
- **THEN** the call is refused with a role error saying the draft belongs to another user

### Requirement: Submitting a draft
The system SHALL submit an `open` draft through `submit_draft(draft_id)` or `POST /api/drafts/{id}/submit`, after which tool calls can no longer queue operations onto it. When `draft_id` is omitted, `submit_draft` SHALL submit the caller's open auto-draft and refuse when there is none. `submit_draft` SHALL return `{draft_id, op_count}`; the HTTP route SHALL return `{ok: true}`. Submitting a draft that is not `open` SHALL be refused.

#### Scenario: Submitting the session draft
- **WHEN** a drafter calls `submit_draft()` with no argument after queuing three operations
- **THEN** the session's open draft becomes `submitted` and the result reports `op_count: 3`

#### Scenario: Submitting twice
- **WHEN** a caller submits a draft that is already submitted
- **THEN** the call is refused saying only open drafts can be submitted

### Requirement: Submission starts internal review
The system SHALL start an internal review attempt when a draft is submitted over either path, provided the review mode is not `off` and the selected provider has credentials. A failure to start review SHALL NOT undo the submission.

#### Scenario: Review off at submission
- **WHEN** a draft is submitted while the review mode is `off`
- **THEN** the draft is `submitted` and has no `review_assessment`

### Requirement: Model-produced drafts are submitted while review is on
The system SHALL submit the draft produced by `ingest` or `connect_statements` itself, and report `submitted_for_review: true`, only when the review mode is not `off`, the draft is still `open` and it holds at least one operation; otherwise the draft SHALL stay `open` and the response SHALL report `submitted_for_review: false`.

#### Scenario: Ingest with review off
- **WHEN** `ingest` creates a draft while the review mode is `off`
- **THEN** the draft stays `open` for curation and the response carries `submitted_for_review: false`

### Requirement: Correcting operations
The system SHALL let a real writer or admin replace an operation's payload or remove an operation on an `open` or `submitted` draft, named by its `operation_ref`: through `revise_draft_operation` and `strike_draft_operation` (returning `{draft_id, operation_ref, revision}`), or through `PATCH /api/drafts/{id}/ops/{operation_ref}` with `{payload, expected_revision}` and `DELETE /api/drafts/{id}/ops/{operation_ref}` (returning `{ok: true, revision}`, 400 for a reference the draft does not hold).

#### Scenario: Drafter tries to revise an operation
- **WHEN** a drafter calls `revise_draft_operation`
- **THEN** the call is refused because it requires the real writer role

#### Scenario: Editing an approved draft
- **WHEN** a curator sends `PATCH /api/drafts/{id}/ops/{operation_ref}` for an approved draft
- **THEN** the response is 400 and the operation is unchanged

### Requirement: Correction refusals
The system SHALL refuse revising or striking an operation that does not exist on the draft, and SHALL refuse both on a draft in a terminal state or with an active reviewed application.

#### Scenario: Revising a missing operation
- **WHEN** a curator calls `strike_draft_operation` with an `operation_ref` the draft does not hold
- **THEN** the call is refused saying the operation was not found in the draft

### Requirement: Discarding an operation from an open draft
The system SHALL let the creator or a real writer remove an operation from an `open` draft through `discard_draft_op(draft_id, operation_ref, expected_revision)`, returning `{draft_id, operation_ref, revision}`. Remaining operations SHALL keep their `seq` numbers, and a newly queued operation SHALL take one more than the highest `seq` still on the draft.

#### Scenario: Discarding the middle operation
- **WHEN** a drafter discards the second of operations 1, 2 and 3 and then queues another write
- **THEN** the remaining operations are numbered 1 and 3 and the new one is numbered 4

### Requirement: Withdrawing and rejecting a draft
The system SHALL let the creator or a real writer withdraw an `open` or `submitted` draft through `POST /api/drafts/{id}/withdraw`, and let a real writer or admin reject one through `POST /api/drafts/{id}/reject`; neither SHALL change live knowledge. Both SHALL be refused with 409 while a reviewed application of the draft is active, and with 400 for a draft that is not `open` or `submitted`.

#### Scenario: Curator rejects a draft
- **WHEN** a curator rejects a submitted draft
- **THEN** the draft becomes `rejected` with the curator as `decided_by` and no queued operation is applied

### Requirement: Alias suggestion operations need individual decisions
The system SHALL NOT let draft operation tools or routes revise or remove an `alias_suggestion` operation, SHALL refuse to approve, reject, withdraw or apply a draft while any of its alias suggestions is still pending, and SHALL skip alias suggestions when replaying a draft. A pending suggestion SHALL be decided individually, by a real writer or administrator or, while `alias_decisions` is on, by the draft reviewer.

#### Scenario: Rejecting a draft with a pending alias suggestion
- **WHEN** a curator rejects a draft holding a pending alias suggestion
- **THEN** the rejection is refused with a message to review alias suggestions individually first

### Requirement: Draft-level review evidence
The system SHALL let only a draft's creator replace the draft's review evidence through `set_draft_review_evidence(draft_id, evidence, expected_revision)` while the draft is `open` or `submitted` and has no active reviewed application. Evidence SHALL be plain text of at most 30,000 characters. The revision SHALL increase only when the evidence changes, and the call SHALL return the draft as `get_draft` does.

#### Scenario: Evidence over the limit
- **WHEN** the creator supplies 30,001 characters of evidence
- **THEN** the call is refused and the draft's revision is unchanged

#### Scenario: Another user supplies evidence
- **WHEN** a writer who did not create the draft calls `set_draft_review_evidence`
- **THEN** the call is refused saying only the draft creator can supply review evidence

### Requirement: Per-operation evidence
The system SHALL let only a draft's creator replace one operation's evidence through `set_operation_evidence(draft_id, operation_ref, evidence, expected_revision)` while the draft is `open` or `submitted`, returning `{draft_id, operation_ref, revision}`. The list SHALL hold at most 5 items, and an empty list SHALL remove the operation's evidence.

#### Scenario: Code evidence for a link
- **WHEN** the creator sets one `code` item with `path: "src/exports/schedule.py"`, `lines: "40-52"`, an excerpt and the claim "Weekly schedules trigger an export job"
- **THEN** `get_draft` shows that item on the operation and the draft's revision has increased

#### Scenario: Six items
- **WHEN** the creator supplies six evidence items for one operation
- **THEN** the call is refused saying at most 5 evidence items are allowed per operation

### Requirement: Evidence item shape
The system SHALL require each operation evidence item to have a `kind` of `code`, `ui`, `doc`, `media` or `other`, a one-line `claim` of 1 to 200 characters, an optional `excerpt` of at most 1,500 characters, and one location: a relative `path` of at most 300 characters (optional `lines` such as `40-52` and a 7 to 40 hex `commit`), an `http(s)` `url` of at most 500 characters, a `statement_id` or `draft_id` (Knowledge-base evidence), or, for `media` items only, a `media_id`.

#### Scenario: Absolute path
- **WHEN** the creator supplies an item whose `path` starts with `/` or contains a `..` segment
- **THEN** the call is refused because the path must be relative to the repository root

#### Scenario: Lines without a path
- **WHEN** an item carries `lines` and a `url` but no `path`
- **THEN** the call is refused

### Requirement: Media evidence
The system SHALL refuse media evidence whose `media_id` does not name stored media, SHALL fill an empty `excerpt` of a media item with the media's alt text and caption, and, once the draft is applied, SHALL attach that media to the statements or entities the operation wrote. A failure to attach media SHALL NOT undo the applied knowledge.

#### Scenario: Screenshot evidence on an applied draft
- **WHEN** a draft whose `upsert_statement` operation carries `media` evidence is approved
- **THEN** the screenshot is attached to the statement that operation created

### Requirement: Draft source metadata
The system SHALL let only the creator attach pull request metadata (`repository`, `pull_request`, `merged_commit`, `workflow_run_id`, `workflow_run_attempt`) to an undecided draft through `attach_draft_source(draft_id, source, expected_revision)`, and let a drafter find their own draft by it through `find_my_draft_by_source(source)` (`{draft: null}` when none matches). A source SHALL belong to at most one draft per creator and SHALL NOT supply source contents to the reviewer.

#### Scenario: Source already used
- **WHEN** a creator attaches a source identical to one on another of their drafts
- **THEN** the call is refused with an error naming the draft that owns it

### Requirement: Stale assessments
The system SHALL mark a review assessment `stale` whenever the draft's current revision differs from the revision the assessment was made against, in `get_draft` and the `GET /api/drafts` summary.

#### Scenario: Evidence changed after review
- **WHEN** the creator changes an operation's evidence after a review attempt completed
- **THEN** the draft's `review_assessment.stale` is `true`

### Requirement: Review settings
The system SHALL keep the review mode (`off`, `review-only`, `auto-apply`), the automatic-application policy (`auto_apply`: `clean` or `with_corrections`), reviewer account, provider (`claude` or `openai`), model ID and reasoning effort in saved instance settings, defaulting to mode `off` and `auto_apply` `clean`, and SHALL disable review rather than fall back to environment values when saved settings are unreadable.

#### Scenario: Fresh instance
- **WHEN** an admin opens the draft review settings on a new instance
- **THEN** the mode is `off`, `auto_apply` is `clean` and saving `off` with no model or reviewer is allowed

### Requirement: Reading review settings
The system SHALL return through `GET /api/draft-review/settings`, to any authenticated caller, the effective settings, readiness (`ready`, `issues`), provider availability, `can_review` and `can_configure`, and to admins also the active writers and admins eligible as reviewer.

#### Scenario: Writer reads the settings
- **WHEN** a writer reads the draft review settings
- **THEN** the response has `can_review: true`, `can_configure: false` and an empty `reviewers` list

### Requirement: Saving review settings
The system SHALL accept `PATCH /api/draft-review/settings` only from an admin, with the review controls and model selection, optional `external_agent` (omitted keeps the saved value), `revision` and `model_revision`, saving them atomically and answering 409 for a stale revision. A mode other than `off` SHALL require a model ID, provider credentials and an active real writer or admin as reviewer, unless `external_agent` is on. Saving SHALL NOT start any review.

#### Scenario: Concurrent admin saves
- **WHEN** two admins save settings from the same loaded revision
- **THEN** the first save succeeds and the second returns 409

#### Scenario: Enabling review without a reviewer
- **WHEN** an admin saves mode `review-only` with no reviewer selected and `external_agent` off
- **THEN** the save is refused naming the missing reviewer

#### Scenario: Enabling review with an external agent
- **WHEN** an admin saves mode `auto-apply` with `external_agent: true`, no model, no reviewer and no provider credentials
- **THEN** the save succeeds and the settings read `ready: true`

#### Scenario: Choosing corrected approvals
- **WHEN** an admin saves `auto_apply: with_corrections`
- **THEN** later `changes_suggested` reviews in `auto-apply` make their corrections and apply the draft

### Requirement: Starting a review on request
The system SHALL let an identified real writer or admin start or fetch a review through `request_draft_review(draft_id, rerun)` (advertised over MCP and on HTTP as `POST /request-draft-review`) and `POST /api/drafts/{id}/review` (always a rerun, returning `{review: ...}`). Without `rerun` the latest attempt SHALL be returned; with it a new attempt SHALL start, unless one is running, which SHALL be returned instead.

#### Scenario: Rerun while running
- **WHEN** a curator requests a rerun while an attempt for the draft is running
- **THEN** the running attempt is returned and no second attempt starts

#### Scenario: Reviewing an open draft
- **WHEN** a curator requests review of an `open` draft
- **THEN** the request is refused saying only submitted drafts can be internally reviewed

### Requirement: Review request refusals
The system SHALL refuse a review request while the mode is `off`, when no model ID is set, when the selected provider lacks credentials (before any attempt is recorded), and for a draft that is not `submitted`.

#### Scenario: Missing credentials
- **WHEN** a curator requests a review while the selected provider has no credentials
- **THEN** the request is refused and no attempt is recorded on the draft

### Requirement: Review attempt record
The system SHALL record each review attempt (id `drv_` plus 12 hex characters), shown as the draft's latest `review_assessment`, with `status` (`running`, `completed`, `failed`), `mode`, `draft_revision`, `stale`, `provider`, `model`, `reviewer_id`, settings revisions, `label`, `rationale`, `questions`, `corrections`, `contradictions`, `attempt`, `retries`, `answers`, `application`, `detail` and `review_id`.

#### Scenario: Completed advisory attempt
- **WHEN** a `review-only` attempt finishes with a `good` label
- **THEN** its record has `status: completed`, `label: good`, `application: unapplied` and no `review_id`

### Requirement: Settings captured per attempt
The system SHALL capture the mode, provider, model, reasoning effort, reviewer and both settings revisions when an attempt is admitted, and SHALL let an attempt edit, reject or apply a draft only when the saved settings at action time still equal the captured ones and both the captured and current mode are `auto-apply`. Otherwise the attempt SHALL end as an advisory assessment.

#### Scenario: Settings change during a run
- **WHEN** an admin saves any settings change while a `auto-apply` attempt is running
- **THEN** the attempt finishes as an advisory assessment and the draft stays `submitted`

### Requirement: Independent reviewer account
The system SHALL act for the configured reviewer account, resolved independently of the submitting caller, and SHALL fail the attempt when that account is not an active real writer or admin. The reviewer account MAY be the draft's creator.

#### Scenario: Reviewer created the draft
- **WHEN** the configured reviewer account is the one that created the submitted draft
- **THEN** the draft is reviewed as any other

### Requirement: Reviewer input
The system SHALL give the reviewer one fresh structured-output model call per review part, with no tools and no author conversation, with the part's operations, their evidence and findings, the draft evidence, the affected knowledge, the link type glossary, correction tool schemas, curator answers, any previous failure, and up to 5 closest live statements per new statement text, best first, within 90,000 characters. Each of several parts SHALL also get an 8,000-character summary of the others.

#### Scenario: Context fills up
- **WHEN** adding another closest live statement would push the context over 90,000 characters
- **THEN** that statement is left out and no further closest statements are added

### Requirement: Affected knowledge
The system SHALL treat as affected knowledge the entities and statements an operation references by `ent_`/`stm_` id, the owners of names it references by `nam_` id, the entities whose names appear in its statement texts, the entities it upserts by name, and, only for `merge_entities`, `move_name`, `rename_name`, `delete_name` and `delete_entity`, the statements that mention an affected entity. Each SHALL be recorded as a precondition with a content fingerprint.

#### Scenario: Statement naming a live concept
- **WHEN** a draft's new statement text names the live concept "Workspace"
- **THEN** the Workspace entity is a knowledge precondition of the review

### Requirement: Draft size limits for review
The system SHALL review a draft too large for one context in connected parts: operations that change the same record, refer to one another's new statements with `@S:N`, or name an entity another operation creates SHALL share a part, packed in operation order into parts that each fit. A connected group whose context without closest statements exceeds 90,000 characters SHALL produce a `reject` assessment asking to narrow the draft, without a model call.

#### Scenario: Draft touching 31 records
- **WHEN** a submitted draft adds a batch of invoice statements and, separately, a workspace concept, together affecting 31 records
- **THEN** the draft is reviewed in two parts and no attempt fails for its size

### Requirement: Reviewable operation families
The system SHALL review only drafts whose operations are all among `upsert_entity`, `upsert_statement`, `upsert_statements`, `patch_statement`, `replace_text`, `upsert_name`, `move_name`, `rename_name`, `merge_entities`, `merge_statements`, `delete_name`, `delete_entity`, `delete_statement`, `add_links`, `remove_links`, `add_entity_links` and `remove_entity_links`. Any other operation kind SHALL produce a `reject` assessment naming the kinds, without a model call.

#### Scenario: Draft with a glossary edit
- **WHEN** a submitted draft contains an `upsert_link_type` operation
- **THEN** the assessment is `reject` with a rationale naming `upsert_link_type` and no model is called

### Requirement: Assessment shape
The system SHALL accept a model assessment only when it has a rationale of 1 to 6,000 characters, at most 12 questions, 12 corrections and 8 contradictions, and a consistent label: `good` and `reject` carry no corrections, questions or contradictions; `changes_suggested` carries corrections and no questions; `needs_context` carries questions and no contradictions. Invalid, incomplete or refused output and provider errors SHALL fail the attempt.

#### Scenario: Good label with corrections
- **WHEN** the model returns label `good` together with a correction
- **THEN** the attempt fails and no review is recorded

### Requirement: Review call limits
The system SHALL bound each review model call by the saved review limits, defaulting to 6,000 output tokens, a 90-second request timeout and no provider retries, and SHALL never fall back to another provider.

#### Scenario: Provider times out
- **WHEN** the provider does not answer within the request timeout
- **THEN** the attempt fails and records the failure in its `detail`

### Requirement: Correction validation
The system SHALL validate every correction before publishing an assessment in any mode: each carries only its action's fields and names an existing `operation_ref` within the reviewed part, `append` instead naming a reviewable tool and a JSON object payload; a struck operation takes no other correction; and every changed or appended payload binds to its tool's parameters with strict types. An invalid correction SHALL fail the attempt with no label and a detail naming the problem.

#### Scenario: Correction for an unknown operation
- **WHEN** the model proposes editing an `operation_ref` the draft does not contain
- **THEN** the attempt fails and its record carries no label

### Requirement: Draft statement references in corrections
The system SHALL fail an attempt whose correction uses a bare `@N` outside an `upsert_statements` batch or past the end of its batch, or an `@S:N` that names no statement of the draft's `upsert_statements` operation at seq `S`, saying how the statement is named.

#### Scenario: Link to a batch statement written as a bare reference
- **WHEN** the model appends an `add_links` correction whose target is `@0` instead of `@3:0`
- **THEN** the attempt fails saying that outside a batch the statement is named as `@<seq>:<index>`

### Requirement: Corrections that remove the whole draft
The system SHALL fail an attempt whose corrections strike every operation of the draft and append none, saying that a draft which should not land is a reject.

#### Scenario: Only operation struck
- **WHEN** the reviewer returns `changes_suggested` striking the one operation of a draft
- **THEN** the attempt fails and nothing is applied

### Requirement: Review-only mode is advisory
The system SHALL, in `review-only` mode, publish the assessment without editing operations, recording an authoritative review, rejecting, applying or waiting for an answer; the draft SHALL stay `submitted` with `application: unapplied`, including when the label is `reject` or `needs_context`.

#### Scenario: Advisory reject
- **WHEN** a `review-only` attempt returns label `reject`
- **THEN** the draft remains `submitted` and awaits a curator

### Requirement: Review state saved under the former applying mode
The system SHALL read review controls whose mode is the former `review-and-apply` (saved row, backup archive, queued agent task) as `auto-apply` only when `application_enabled` is exactly `true` and as `review-only` otherwise, SHALL keep any other mode, and SHALL store them in the current shape at startup. The settings request SHALL refuse both former names. A review attempt saved under `review-and-apply` SHALL read as `auto-apply` only when it recorded a review or an outcome.

#### Scenario: Former applying mode saved with the switch off
- **WHEN** an instance whose saved controls are `review-and-apply` with `application_enabled: false` starts on this version
- **THEN** its mode is `review-only`, the saved controls carry no `application_enabled`, and no draft is applied unattended

#### Scenario: Former applying mode without the switch
- **WHEN** a backup whose review controls are `review-and-apply` with no `application_enabled` is restored
- **THEN** the restored mode is `review-only`

#### Scenario: Request from a page opened before the rename
- **WHEN** an admin's settings request carries mode `review-and-apply` or an `application_enabled` field
- **THEN** it is refused with status 422 and the saved settings are unchanged

#### Scenario: Agent review queued before the rename
- **WHEN** an agent submits a review whose task and attempt were saved under `review-and-apply`
- **THEN** the attempt completes as an advisory assessment with `application: unapplied`

### Requirement: Review-and-apply outcomes
The system SHALL, in `auto-apply` mode, record an authoritative review and act on it: a `reject` SHALL finalize the draft as `rejected` with `application: rejected`; a `good` draft SHALL be recorded `accepted` and applied through reviewed application with `application: applied`. A `changes_suggested` assessment SHALL, under `auto_apply` `clean`, end `held`, making no correction and recording no review.

#### Scenario: Changes suggested under the clean policy
- **WHEN** the reviewer returns `changes_suggested` with `auto_apply` `clean`
- **THEN** the draft stays `submitted` and unchanged, and the attempt ends `held` with its corrections

#### Scenario: Changes suggested and applied
- **WHEN** the reviewer returns `changes_suggested` striking a duplicate statement operation with `auto_apply` `with_corrections`
- **THEN** the operation is struck, a `refined` review is recorded against the new revision and the draft is applied and becomes `approved`

#### Scenario: Correction leaves a phrasing finding
- **WHEN** a corrected draft still holds a statement the phrasing check would refuse
- **THEN** the attempt fails naming the operation and finding, and none of the corrections remain

### Requirement: Correction batch safety
The system SHALL roll back every automatic correction and fail the attempt when the corrected draft still has operation findings or a correction touches knowledge the review did not inspect.

#### Scenario: Correction touches uninspected knowledge
- **WHEN** an appended correction links to a live statement the reviewer was not given
- **THEN** the attempt fails and none of its corrections remain on the draft

### Requirement: Exact-state checks before automatic action
The system SHALL, before any automatic action, verify that the draft is still `submitted`, its revision is unchanged, and the affected and supporting knowledge records read for the review still match; otherwise the attempt SHALL fail asking for a rerun.

#### Scenario: Live statement changes during review
- **WHEN** a closest live statement given to the reviewer is edited before the attempt acts
- **THEN** the attempt fails saying supporting knowledge changed during review and nothing is applied

### Requirement: Questions for a person
The system SHALL, when a `auto-apply` attempt returns `needs_context`, record an authoritative `needs_context` review carrying the questions, set `application: needs_human`, file a knowledge gap naming the draft and the questions, and leave the draft `submitted`.

#### Scenario: Reviewer asks whether two concepts are the same
- **WHEN** the reviewer cannot tell whether a new concept "Billing workspace" is the live concept "Workspace"
- **THEN** the draft stays submitted, its assessment lists the question with `application: needs_human`, and an open knowledge gap names the draft

### Requirement: Answering the reviewer
The system SHALL accept `POST /api/drafts/{id}/review/answer` with `run_id` and an `answer` of 1 to 6,000 characters from a real writer or admin or a curation agent's `answered` release, only when that run is the draft's latest, has `application: needs_human` and the draft has not changed since; it SHALL store the answer with the answerer's id and the questions it answers, carry all earlier answers to every later attempt, start a new attempt and return `{review: ...}`.

#### Scenario: Answer after the draft changed
- **WHEN** a curator answers a question after the draft's evidence was changed
- **THEN** the answer is refused saying the draft changed after the reviewer asked

#### Scenario: Answer to an older run
- **WHEN** a curator answers with a `run_id` that is no longer the draft's latest attempt
- **THEN** the answer is refused asking to reload

#### Scenario: Agent's answer reaches the reviewer
- **WHEN** a curation agent answers a reviewer question with code evidence
- **THEN** the next attempt's context carries the answer, the agent's id and its evidence

### Requirement: Contradictions resolved in favour of the draft
The system SHALL, after automatically applying a draft whose assessment lists contradictions, file one open knowledge gap per contradiction naming the draft and the contradicted live statement id.

#### Scenario: New statement contradicts a live one
- **WHEN** an applied draft's assessment lists a contradiction with live statement `stm_…` and its resolution
- **THEN** an open knowledge gap references the draft and that statement

### Requirement: Retry sweep
The system SHALL, every 60 seconds while the mode is not `off` and credentials are present, retry a submitted draft's latest attempt that failed without recording a review, once 5 minutes times 2 to the power of its retry count have passed since it finished, within the review failure limit, and only while that failure is under 160 minutes old or under twice that wait. Each retry SHALL be a first attempt. `MYCELIUM_DISABLE_BACKGROUND_WORK=1` SHALL disable the sweep.

#### Scenario: Failure older than the window
- **WHEN** a draft's latest attempt failed more than 160 minutes ago, as in a restored copy of another instance
- **THEN** the sweep does not retry it and the draft is listed in the backlog

### Requirement: Interrupted attempts
The system SHALL, at startup, mark attempts left `running` as `failed` so the sweep retries them, except attempts an unfinished agent task still serves, and SHALL restore the actual outcome (`applied`, `rejected` or `needs_human`) from durable review and application receipts for attempts that recorded one before the interruption. No startup step SHALL start model work or replay an uncommitted application.

#### Scenario: Restart after the application committed
- **WHEN** the process stops after a reviewed application committed but before the attempt was finalized
- **THEN** after restart the attempt reads `application: applied` and is not retried

#### Scenario: Restart while an agent has not reviewed yet
- **WHEN** the process restarts while a `draft_review` task waits for an agent
- **THEN** the attempt is still `running` and the task can be claimed

### Requirement: Review backlog
The system SHALL let an admin list through `GET /api/draft-review/backlog` the submitted drafts the current configuration has not reached, oldest first and without alias-suggestion-only drafts, as `{draft_ids, external_agent, job}` with the latest job. `POST /api/draft-review/backlog` SHALL start that job and return `{job}`, refused while the mode is `off` or a job is unfinished.

#### Scenario: Switching review on
- **WHEN** an admin turns review on with three drafts submitted while it was off and posts the backlog
- **THEN** the job reviews those three drafts one at a time, oldest first, and finishes with `reviewed: 3`

### Requirement: Backlog membership
The system SHALL count a submitted draft as backlog when its latest attempt is missing, failed without a recorded review, a stale or other-mode advisory assessment, any unapplied assessment without a recorded review in `auto-apply`, a question whose draft changed since, or held corrections whose draft changed since or, while an external agent reviews, at all. Running attempts SHALL NOT count. With an external agent the backlog job queues a task per draft.

#### Scenario: Advisory assessment after switching mode
- **WHEN** the mode changes from `review-only` to `auto-apply`
- **THEN** drafts holding only a `review-only` assessment appear in the backlog

#### Scenario: Held corrections
- **WHEN** a draft's latest attempt is `held`, the draft has not changed since and draft review runs on a model
- **THEN** the draft is not in the backlog

#### Scenario: Held corrections with an external agent
- **WHEN** draft review is set to External agent and a draft's latest attempt is `held`
- **THEN** the draft is in the backlog, and the backlog job queues a `draft_review` task for it whose brief carries the held review

### Requirement: Recording a review externally
The system SHALL offer real writers and admins, over HTTP only, `record_draft_review` with outcome `accepted`, `refined`, `rejected` or `needs_context`, refused unless the draft is `submitted` and the revision and every operation-derived precondition still match, and refused for `accepted` or `refined` while questions or operation findings remain. A `rejected` outcome SHALL finalize the draft as `rejected`.

#### Scenario: Accepting with an open question
- **WHEN** a curator records an `accepted` review with one unresolved question
- **THEN** the call is refused saying accepted reviews cannot contain unresolved findings

### Requirement: Applying a recorded review
The system SHALL offer real writers and admins, over HTTP only, `apply_reviewed_draft(draft_id, review_id)`, which requires `auto-apply` mode unless the application's knowledge write already landed, a `submitted` draft, and an `accepted` or `refined` review without unresolved questions at the draft's current revision whose knowledge preconditions still hold, and which returns an already committed receipt with `recovered: true` instead of applying twice.

#### Scenario: Knowledge changed after the review
- **WHEN** `apply_reviewed_draft` is called after an entity the review fingerprinted was edited
- **THEN** the application is recorded as failed and refused saying affected knowledge changed after the recorded review

#### Scenario: Recovering a committed application
- **WHEN** `apply_reviewed_draft` is called again for a review whose application already committed
- **THEN** the stored receipt is returned with `recovered: true` and nothing is replayed

### Requirement: Manual approval
The system SHALL let a real writer or admin approve an `open` or `submitted` draft through `POST /api/drafts/{id}/approve`, independently of review mode, by recording an `accepted` review by that curator ("Approved by hand.") and claiming the application in one transaction before replaying, and SHALL return `{ok: true, applied, skipped, results}`. Approval SHALL answer 409 while a reviewer's application of the draft is active.

#### Scenario: Drafter approves their own draft
- **WHEN** a drafter calls the approve route for their own draft
- **THEN** the response is 403

### Requirement: Manual approval recovery
The system SHALL, when an earlier manual approval committed the knowledge but did not finalize the draft, finalize the recorded result on the next approval instead of replaying the operations again.

#### Scenario: Crash after the substrate commit
- **WHEN** the process stops after a manual approval committed its knowledge and the curator approves again after restart
- **THEN** the draft becomes `approved` and no operation is applied twice

### Requirement: All-or-nothing replay
The system SHALL apply a draft by replaying its operations in `seq` order as the applying principal in one substrate transaction, restoring both vector indexes and changing nothing when any operation fails or any statement is refused. When statements are refused, approval SHALL answer 422 with a message and a `rejections` list of `seq`, `kind`, `text` and `reasons` per statement. Phrasing SHALL be checked at application, not when an operation is queued.

#### Scenario: One statement breaks a phrasing rule
- **WHEN** a curator approves a draft in which one of five batched statements violates a phrasing rule
- **THEN** none of the five statements is written, the draft keeps its status, and the 422 response lists the refused statement with its reasons

### Requirement: Cross-operation references
The system SHALL resolve a payload value of the form `@<seq>:<index>` at replay to the id of the statement created at position `<index>` by the `upsert_statements` operation at `<seq>`, SHALL leave bare `@N` values to the batch tool, and SHALL report an operation finding for a reference to a missing, later or non-batch operation or an out-of-range position.

#### Scenario: Link to a statement from an earlier batch
- **WHEN** an `add_links` operation at seq 3 targets `@1:0` and seq 1 is an `upsert_statements` batch
- **THEN** at replay the link targets the id of the first statement that batch created

### Requirement: Tolerating obsolete operations at replay
When replaying a draft, the system SHALL skip operations whose tool is no longer registered for draft writes and drop payload keys the tool no longer accepts. Both findings (`obsolete_tool`, `unknown_parameters:…`) SHALL block recording an accepted review and reviewed application while allowing manual approval.

#### Scenario: Old draft with a removed tool
- **WHEN** a curator approves a draft containing an operation for a tool that has since been removed
- **THEN** that operation is reported as skipped and the rest of the draft is applied

### Requirement: Applying a draft resolves its gaps
The system SHALL resolve, in the same transaction that applies a draft, every open knowledge gap filed about that draft, whether it was approved by hand or applied by the reviewer. Contradiction gaps filed after an automatic application SHALL stay open.

#### Scenario: Answered question lands
- **WHEN** a draft whose question gap was answered is applied
- **THEN** that question gap is resolved

### Requirement: Rejection gaps
The system SHALL file a knowledge gap naming the draft for every automatic rejection, whether by a `reject` label or after two failed attempts.

#### Scenario: Reviewer rejects a draft
- **WHEN** a `auto-apply` attempt rejects a draft
- **THEN** an open knowledge gap says the draft was rejected by the internal reviewer and gives its rationale

### Requirement: Quarantine turns review off
The system SHALL treat the review mode as `off` while the instance is quarantined, without changing the saved settings (see the `operations` capability).

#### Scenario: Submission during quarantine
- **WHEN** a draft is submitted while the instance is quarantined and review is saved as `auto-apply`
- **THEN** no review attempt starts

### Requirement: Rerun and rejection after a failed attempt
The system SHALL, in `auto-apply` mode, start one more attempt (`attempt: 2`) when an attempt fails without recording a review, passing the failure to the reviewer; when that second attempt also fails, the draft SHALL be rejected with an authoritative `rejected` review and a knowledge gap, unless the failure came from the model provider, which SHALL leave the draft `submitted`.

#### Scenario: Invalid correction twice
- **WHEN** both attempts on a draft fail because a correction leaves a phrasing finding
- **THEN** the draft is rejected with a rationale saying automatic review failed twice

#### Scenario: Provider outage
- **WHEN** both attempts fail with a model provider error
- **THEN** the draft remains `submitted`

### Requirement: Part-wise review outcome
The system SHALL act on a draft reviewed in parts only as a whole: a `reject` from any part SHALL reject the draft with that part's rationale, otherwise a `needs_context` from any part SHALL make the draft wait with that part's questions, otherwise every part's corrections SHALL be held together or, under `auto_apply` `with_corrections`, applied together and the draft applied.

#### Scenario: One part rejects
- **WHEN** a draft is reviewed in two parts and the second part returns `reject`
- **THEN** no operation of either part is applied and the draft is rejected with a rationale naming part 2

#### Scenario: Both parts correct their own operations
- **WHEN** each of two parts returns `changes_suggested` editing one of its own operations, with `auto_apply` `with_corrections`
- **THEN** both edits are applied in one transaction and the draft is applied

### Requirement: Part assessments
The system SHALL keep one assessment for a draft reviewed in parts, whose `parts` lists each part's `operation_refs`, `label`, `rationale`, `questions`, `corrections` and `contradictions`; a draft reviewed whole SHALL have empty `parts`.

#### Scenario: Draft reviewed in two parts
- **WHEN** a draft is reviewed in two parts that both return `good`
- **THEN** its assessment has label `good` and two `parts`, each listing its own operations

### Requirement: Review token cap
The system SHALL estimate, before any model call, the tokens reviewing a draft could use from its parts' context sizes and the output token bound, and SHALL produce a `reject` assessment naming the estimate, the number of parts and the cap when the estimate exceeds the draft review `max_draft_tokens` product setting (default 300,000; 0 means no cap).

#### Scenario: Draft over the cap
- **WHEN** `max_draft_tokens` is 100 and a submitted draft is reviewed
- **THEN** the draft receives a `reject` assessment asking to split it and no model is called

### Requirement: Stale draft refusal
The system SHALL produce a `reject` assessment without a model call when an operation would overwrite an entity or statement whose current content was written after the draft was created, by a direct edit or by another applied draft created later, or that no longer exists. An operation that leaves the record's content unchanged SHALL NOT count.

#### Scenario: Direct edit after the draft
- **WHEN** a writer edits an invoice statement after a draft that replaces its text was created
- **THEN** the draft is rejected saying the statement changed after the draft was written, and nothing is applied

#### Scenario: Two drafts on one statement
- **WHEN** two pending drafts replace the same statement's text and the newer one is applied first
- **THEN** the older draft is rejected as stale, while the newer one applies whatever the order

### Requirement: Backlog job control
The system SHALL report a backlog job's `status` (`running`, `paused`, `finished`), `used_tokens`, `reviewed`, `remaining`, `detail`, `started_at` and `finished_at`, SHALL pause it after the draft under review on `POST /api/draft-review/backlog/pause`, and SHALL continue it on `POST /api/draft-review/backlog/resume`.

#### Scenario: Pause and resume
- **WHEN** an admin pauses a running backlog job reviewing three drafts after the first
- **THEN** the job is `paused` with `reviewed: 1`, and after resume it finishes with `reviewed: 3`

### Requirement: Accepting held corrections
The system SHALL accept `POST /api/drafts/{id}/review/accept` with `run_id` and optional `corrections` from a real curator, refused unless that run is the draft's latest, ended `held`, and the draft has not changed since. It SHALL then make the corrections and approve the draft as the curator, and the run SHALL end `applied`.

#### Scenario: Accepting the suggestion
- **WHEN** a curator accepts a held review without supplying corrections
- **THEN** the reviewer's corrections are made, the draft is approved and the run ends `applied`

#### Scenario: Draft changed since the review
- **WHEN** a curator accepts after the draft's revision changed
- **THEN** the request is refused asking for the review to run again, and the draft is unchanged

### Requirement: Restated tool names on corrections
The system SHALL accept a correction other than `append` that also names the tool of the operation it targets, dropping the redundant tool name instead of failing the attempt.

#### Scenario: Strike naming its own tool
- **WHEN** the model strikes an `upsert_statements` operation and also sets `tool_name: "upsert_statements"`
- **THEN** the correction is applied as a plain strike

### Requirement: Corrections a curator accepts
The system SHALL make the corrections a curator supplies, or the held run's own when none are supplied, after validating them as the reviewer's are, in one transaction, refusing the result if it leaves an operation finding. The run's detail SHALL say whether the corrections were the reviewer's or edited.

#### Scenario: Accepting an edited suggestion
- **WHEN** a curator accepts with one correction whose text differs from the reviewer's
- **THEN** the curator's correction is made instead and the detail says the corrections were edited

### Requirement: Precise corrections
The system SHALL let a correction change one thing: `edit` sets one statement's `text` or `kind`, or an entity's `description`; `add_link` and `drop_link` name one link by both ends, type and, where needed, its `when` tree; `drop_statement` names one batch statement; `strike` names an operation; `append` adds one. Indices and `@` references SHALL name the draft as submitted.

#### Scenario: Editing a statement by index
- **WHEN** a correction edits statement 2 of an `upsert_statements` batch and another drops statement 0
- **THEN** the edit lands on the statement submitted as 2

#### Scenario: Correction to a batch link
- **WHEN** a correction adds a link from a batch's `@0` to live statement `stm_…`
- **THEN** the link is added to statement 0 of that batch and nothing else changes

### Requirement: Corrections leave everything else intact
The system SHALL move later statements and every `@N` and `@S:N` reference with a dropped statement, refuse to drop a statement another operation still names, and refuse a correction set whose result changes, renumbers or drops any operation, statement or link it does not name.

#### Scenario: Editing one statement of a batch
- **WHEN** a correction edits the text of statement 1 of a four-statement batch whose statements carry links and conditions
- **THEN** only that statement's text changes and every other statement, link and condition is as submitted

#### Scenario: Dropping a statement other statements refer to
- **WHEN** a correction drops statement 0 of a batch whose statement 3 has an incoming link from `@1` with condition `@2`
- **THEN** the link becomes from `@0` with condition `@1`, still naming the same statements

#### Scenario: Dropping a statement still named
- **WHEN** a correction drops a batch statement that another operation names as `@S:N`
- **THEN** the attempt fails saying which operation still names it

### Requirement: Applying corrections automatically
The system SHALL, under `auto_apply` `with_corrections`, apply a `changes_suggested` assessment's corrections in one draft transaction, record a `refined` review against the corrected revision and apply the draft.

#### Scenario: Corrected draft lands
- **WHEN** the reviewer returns `changes_suggested` editing one statement's text with `auto_apply` `with_corrections`
- **THEN** the edited text is applied and the attempt ends `applied`

### Requirement: Backlog review without a budget
The system SHALL run a started backlog review in one background job, held in the server process and forgotten on restart, that reviews one draft at a time and each at most once, and before each draft SHALL finish when no waiting draft is left, or pause with a `detail` saying why when review can no longer run, as when it is switched off or loses its credentials. The job SHALL set no token budget; each review is bounded by `max_draft_tokens`.

#### Scenario: Runs to the end
- **WHEN** an admin starts a backlog job over three waiting drafts whose reviews use 1,000 tokens each
- **THEN** the job finishes with `reviewed: 3` and `used_tokens: 3000`

### Requirement: Attempts an earlier budget paused
The system SHALL, at startup and when restoring an archive, record an attempt an earlier version's monthly AI budget left `paused` as `failed`, after which it SHALL be treated as any other failed attempt.

#### Scenario: Upgrading with a paused review
- **WHEN** an instance upgrades with a submitted draft whose latest attempt is `paused`
- **THEN** the attempt is `failed`

#### Scenario: Restoring an archive with a paused review
- **WHEN** an archive whose drafts hold a `paused` attempt is restored
- **THEN** the restored attempt reads as `failed` without a restart

### Requirement: Reviewer alias decisions
While `alias_decisions` is on and review is not `off`, the system SHALL review drafts of only alias suggestions on submission. Each assessment SHALL carry `alias_decisions`: one per pending `alias_suggestion` operation of its part unless the label is `needs_context`, each `accept` or `reject` with a `quote` found in the suggestion's source text and a `reason`. Breaking these rules SHALL fail a model attempt or refuse an agent's submission with findings.

#### Scenario: Quote not in the source
- **WHEN** an agent reviewer decides a suggestion with a quote its source text does not contain
- **THEN** the submission is refused with a finding and the suggestion stays pending

#### Scenario: Setting off
- **WHEN** `alias_decisions` is off and a draft of only alias suggestions is submitted
- **THEN** no review starts and each suggestion waits for a person

### Requirement: Applying reviewer alias decisions
In `auto-apply` the system SHALL make each reviewer alias decision through the suggestion's accept or reject path as the reviewer, recording the quote and reason, and SHALL settle a suggestion that changed since as Stale alias suggestions under review describes. In `review-only` the decisions SHALL stay advisory. With `alias_decisions` off, a draft containing alias suggestions SHALL receive only an advisory assessment.

#### Scenario: Reviewer accepts an alias
- **WHEN** review is `auto-apply`, `alias_decisions` is on and the reviewer accepts a suggestion quoting its source
- **THEN** the alias is added, the decision records the reviewer, quote and reason, and a draft of only that suggestion closes as approved

#### Scenario: Review only
- **WHEN** review is `review-only` and the reviewer decides a suggestion
- **THEN** the suggestion stays pending for a person

### Requirement: Alias decision setting
The system SHALL keep whether the reviewer decides alias suggestions (`alias_decisions`) in the saved review controls, default off, read saved controls without it as off, and count a draft of only alias suggestions as backlog only while it is on.

#### Scenario: Upgraded instance
- **WHEN** an instance saved its review controls before `alias_decisions` existed
- **THEN** the controls load with `alias_decisions` off

#### Scenario: Alias-only draft
- **WHEN** a submitted draft holds only alias suggestions and `alias_decisions` is off
- **THEN** the draft is not in the backlog

### Requirement: AI answers to the reviewer's questions
While `answer_questions` is on (saved with the review controls, default off, read as off from controls saved without it), the system SHALL, after a server-model review in `auto-apply` asks a person, make one answer attempt on the same draft-review model from the draft, its operations and evidence, the statements the review relied on and statements found for each question, at most twice per draft.

#### Scenario: Setting off
- **WHEN** `answer_questions` is off and the reviewer asks a person
- **THEN** no answer attempt is made

### Requirement: Grounding an AI answer
An AI answer SHALL be recorded only when the model says the sources settle every question and every source quote is found in the named supplied statement or the draft's evidence; it SHALL be recorded as an answer from `model:<model>` with those quotes as evidence and the draft reviewed again. Otherwise the run SHALL note that no grounded answer was found and the question SHALL stay open for an agent or a person.

#### Scenario: Grounded answer
- **WHEN** the reviewer asks whether exports run nightly and a supplied statement says "Exports run every night at 02:00"
- **THEN** the answer is recorded with that statement as evidence and the draft is reviewed again

#### Scenario: Not settled by the sources
- **WHEN** the model answers with a quote no supplied statement contains
- **THEN** no answer is recorded, the run notes why, and the question stays open

### Requirement: Final refusals under an external reviewer
While `reject_refused` is on (saved with the review controls, default off, read as off from controls saved without it) and draft review runs on an external agent in `auto-apply`, the system SHALL reject a draft it refuses before review (unsupported operations, newer knowledge, too large) as the agent that claimed its task, with the refusal as the rationale and a rejection gap, instead of leaving an advisory rejection for a person.

#### Scenario: Draft too large for review
- **WHEN** an agent claims the review of a draft with more parts than review allows
- **THEN** the draft is rejected by that agent with the size refusal as the rationale, and no brief is returned

#### Scenario: Setting off
- **WHEN** `reject_refused` is off and the server refuses a draft before review
- **THEN** the assessment is an advisory rejection and the draft stays submitted

### Requirement: Knowledge-base evidence
An evidence item SHALL be accepted when it locates its excerpt by a knowledge-base `statement_id` (`stm_…`) or by the `draft_id` of a draft whose review evidence it quotes.

#### Scenario: Statement evidence
- **WHEN** an item has `kind: doc`, a `statement_id` of a live statement and an excerpt of its text
- **THEN** the item is accepted and the draft screen links the statement

### Requirement: Stale alias suggestions under review
When a reviewer decides an alias suggestion whose source text changed since the scan, the system SHALL reject it as the reviewer with the reason that the supporting statement changed; when only its concept names changed, it SHALL refresh the suggestion against the current names and review the draft again.

#### Scenario: Source changed since the suggestion
- **WHEN** the reviewer decides a suggestion whose supporting statement was edited after the scan
- **THEN** the suggestion is rejected as the reviewer, saying the supporting statement changed

#### Scenario: Names changed since the suggestion
- **WHEN** the reviewer decides a suggestion whose concept gained a name after the scan
- **THEN** the suggestion is refreshed and a new review of the draft starts

### Requirement: AI answer limit
The system SHALL let the draft-review model answer again after its first answer at most `answer_retries` times in a row (draft review limits, default 2), counting the model's answers and curation agents' answers (those with evidence) since the last answer a person gave. At the limit the run SHALL note "Stopped AI answers after N; the questions wait for a person." and make no model call.

#### Scenario: Limit reached
- **WHEN** `answer_retries` is 0, the model answered once and the reviewer asks again
- **THEN** no answer attempt is made and the run notes that AI answers stopped

#### Scenario: A person answered in between
- **WHEN** a person answered after the model's last answer and the reviewer asks again
- **THEN** the model may answer again

### Requirement: Refreshed review limit
The system SHALL start another review after refreshed alias suggestions at most `refresh_reviews` times in a row (draft review limits, default 2). At the limit the run SHALL note that it stopped reviewing again, which an external agent's closed task carries as its summary, and the draft SHALL stay in the review backlog for an admin; a review a person or the backlog starts SHALL count from zero.

#### Scenario: Limit reached
- **WHEN** `refresh_reviews` is 0 and a review refreshes a suggestion
- **THEN** no further review starts and the run notes why

### Requirement: Review failure limit
The system SHALL count the immediate rerun of a failed review and every sweep retry toward one limit, `failure_retries` (draft review limits, default 2); a sweep retry gets the rerun only while the limit allows. Past the limit the draft's review SHALL be listed as a stopped automation, and nothing retries it until the draft changes or an admin retries it, which starts the count over.

#### Scenario: Past the limit
- **WHEN** the provider keeps failing and a draft's review has been retried `failure_retries` times
- **THEN** the sweep does not retry it again, and Knowledge health lists it as stopped with the last failure

#### Scenario: Admin retry
- **WHEN** an admin retries the stopped draft review
- **THEN** the next sweep reviews the draft again with a fresh count

### Requirement: Questions curation agents answered too often
The system SHALL NOT offer a reviewer's question as a curation item once the model and curation agents answered the draft's questions more often in a row than `answer_retries` allows; it waits for a person.

#### Scenario: Curation agents keep answering
- **WHEN** curation agents and the model answered more often in a row than `answer_retries` allows and the reviewer asks again
- **THEN** the question is not offered as a curation item

### Requirement: Deciding a draft over MCP
The system SHALL offer real writers and admins `review_draft(draft_id, verdict, expected_revision, reason, corrections, question, evidence)` over MCP for a `submitted` draft, in every review mode. `approve` SHALL apply the draft as a manual approval does; `approve_with_corrections` SHALL validate and make the corrections as accepting held corrections does, then approve the corrected draft, changing nothing if a correction does not fit or leaves an operation finding.

#### Scenario: Agent approves under review-only
- **WHEN** an admin agent approves a submitted invoice-export draft while the review mode is `review-only`
- **THEN** the draft is applied, becomes `approved` with the agent as `decided_by`

#### Scenario: Agent corrects a statement
- **WHEN** an agent approves with an `edit` correction changing a statement's text
- **THEN** the corrected text is applied and the original text is not

### Requirement: Rejecting or asking over MCP
The system SHALL, for `review_draft` verdict `reject`, require a reason and close the draft as a manual rejection does, and for verdict `needs_context`, require a question, file it as a knowledge gap naming the draft and leave the draft `submitted`.

#### Scenario: Rejection without a reason
- **WHEN** an agent calls `review_draft` with verdict `reject` and no reason
- **THEN** the call is refused and the draft stays `submitted`

#### Scenario: Asking a person
- **WHEN** an agent decides `needs_context` asking whether exports are limited to paid plans
- **THEN** a knowledge gap naming the draft holds the question and the draft stays `submitted`

### Requirement: Agent decision refusals
The system SHALL refuse `review_draft` and `reopen_draft` from a caller that is not a real writer or admin, SHALL refuse `review_draft` when the draft's revision differs from `expected_revision`, and SHALL refuse an approval when a record the draft changes was rewritten after the draft was written, as the stale draft refusal defines it.

#### Scenario: Own draft
- **WHEN** a writer agent calls `review_draft` with `approve` on a submitted draft it created
- **THEN** the draft is applied and its decision names the agent

#### Scenario: Statement edited after the draft
- **WHEN** a statement is edited directly after a draft that patches it was written, and an agent approves that draft
- **THEN** the approval is refused naming the newer change and nothing is applied

### Requirement: Reopening a rejected draft
The system SHALL let a real writer or admin return a `rejected` draft to `submitted`, through `reopen_draft(draft_id, reason)` over MCP or `POST /api/drafts/{id}/reopen` with a `reason`, clearing its decision. Reopening SHALL be refused for a draft that is not `rejected` and for one whose changed records were rewritten after it was written. A reopened draft SHALL NOT be reviewed automatically again on that account.

#### Scenario: Reconsidering a reviewer rejection
- **WHEN** an agent reopens a draft the automatic reviewer rejected and then approves it
- **THEN** the draft is applied and its decisions read rejected, reopened, approved

#### Scenario: Withdrawn draft
- **WHEN** a writer tries to reopen a withdrawn draft
- **THEN** the request is refused

### Requirement: Draft decision log
The system SHALL record every approval, rejection, reopening and question made by a person in the web app or by `review_draft` and `reopen_draft`, with its action, decider, time, reason, evidence items and the corrections made, and SHALL return them in order as the draft's `decisions`. The automatic reviewer's own outcomes SHALL stay in its review assessment.

#### Scenario: Person rejects in the web app
- **WHEN** a curator rejects a draft with **Reject** and reopens it with a reason
- **THEN** the draft's `decisions` list a rejection and a reopening by that curator, the second with the reason

### Requirement: Withdrawing a draft over MCP
The system SHALL advertise `withdraw_draft(draft_id)` to drafters and above, withdrawing an open or submitted draft for its creator or a real writer or admin, as `POST /api/drafts/{id}/withdraw` does.

#### Scenario: Someone else's draft
- **WHEN** a drafter withdraws a draft another drafter created
- **THEN** the call is refused and the draft is unchanged

### Requirement: Answering the reviewer over MCP
The system SHALL advertise `answer_draft_review(draft_id, run_id, answer)` to real writers and admins, answering the questions review run `run_id` asked and reviewing the draft again with the answer, as `POST /api/drafts/{id}/review/answer` does.

#### Scenario: Drafter answers
- **WHEN** a drafter calls `answer_draft_review`
- **THEN** the call is refused for want of a real writer role

### Requirement: Reviewing the backlog over MCP
The system SHALL advertise `manage_draft_review_backlog(action)` to real admins only, where `status` lists the submitted drafts the reviewer has not reached with the last backlog job, and `start`, `pause` and `resume` control that job as Settings → Draft review does.

#### Scenario: Pausing the backlog
- **WHEN** an admin agent pauses a running backlog review
- **THEN** the review stops after the draft under review

### Requirement: Writers and admins can propose instead of writing live
The system SHALL treat a real writer or admin whose request carries the propose-as-draft marker as a drafter for that request, so their substrate writes are queued onto their own open draft exactly as a drafter's are. A request without the marker SHALL be unchanged. The marker MUST only narrow: a reader or drafter sending it gains no permission.

#### Scenario: A writer proposes an edit
- **WHEN** a writer sends the marker while editing the text of "An invoice has a due date." and adding the statement "An export runs nightly."
- **THEN** both are queued on the writer's open draft and the live knowledge base is unchanged

#### Scenario: Without the marker
- **WHEN** the same writer edits a statement without the marker
- **THEN** the edit is written live and no operation is queued

#### Scenario: A reader sends the marker
- **WHEN** a reader sends a write with the marker
- **THEN** the write is refused as it would be without it

#### Scenario: Deciding drafts while proposing
- **WHEN** a writer sends the marker on a request to approve a draft
- **THEN** the request is refused, as it is for a drafter

### Requirement: Propose as draft mode in the web app
The web app SHALL offer writers and admins a **Propose as draft** mode that sends the marker on knowledge requests. While it is on, the web app SHALL show the caller's open draft with its operation count and a link to it, and SHALL let the person switch the mode off.

#### Scenario: The mode is on
- **WHEN** a writer with the mode on stages two changes
- **THEN** a banner shows two changes in their draft, linking to the draft

#### Scenario: Switching it off
- **WHEN** the writer switches the mode off and edits a statement
- **THEN** the banner is gone and the edit is written live

### Requirement: Empty server drafts are withdrawn
The system SHALL, on each start, withdraw every open draft that has no operations, no creator and no repository source, recording `upgrade` as the one who withdrew it. Open drafts with operations, and drafts a person, agent or repository created, SHALL stay as they are, even when empty.

#### Scenario: An automation's empty draft
- **WHEN** the server starts with an open draft that has no operations and no creator
- **THEN** the draft is `withdrawn` and its `decided_by` is `upgrade`

#### Scenario: A drafter's empty draft
- **WHEN** the server starts with a drafter's open draft that has no operations
- **THEN** the draft stays `open`

### Requirement: Opening a draft over MCP
The system SHALL advertise `open_draft(title?)` to drafters, writers and admins, returning the caller's open draft as its id, status `open`, title, operation count and whether this call created it. A reader SHALL be refused. The caller stages writes on the draft by passing its id as `draft_id` and submits it with `submit_draft`.

#### Scenario: A writer proposes an edit over MCP
- **WHEN** a writer calls `open_draft`, then edits the text of "An invoice export link is valid for 24 hours." with that `draft_id`, then calls `submit_draft` with it
- **THEN** the edit is queued on the writer's draft, the live statement is unchanged, and the draft is submitted with one operation

#### Scenario: A reader
- **WHEN** a reader calls `open_draft`
- **THEN** the call is refused

### Requirement: One open draft per caller
The system SHALL return the caller's open draft from `open_draft` when one is open under the key a drafter's writes use, ignoring `title`, and SHALL otherwise create one owned by the caller. A draft the caller opened SHALL stay open until they submit or withdraw it, even while it holds no operations.

#### Scenario: Opening again while a draft is open
- **WHEN** a writer calls `open_draft` again before submitting
- **THEN** the same draft is returned, not created, with its operation count

#### Scenario: Another person's draft
- **WHEN** a second writer calls `open_draft` while the first writer's draft is open
- **THEN** the second writer gets a new draft of their own

#### Scenario: Discarding an unused draft
- **WHEN** the writer withdraws the draft they opened before staging anything
- **THEN** the draft is withdrawn and no longer counts among the drafts open with their authors

### Requirement: Review against current knowledge
The draft screen SHALL load the live records targeted by the draft and show outgoing relationships removed by statement replacement. Approval from the screen, including with suggested corrections, SHALL check that the reviewed knowledge is unchanged before writing.

#### Scenario: Another writer changes a target during review
- **WHEN** a curator approves a draft whose live target changed since the preview
- **THEN** the server refuses the stale approval and the screen shows the refreshed comparison
