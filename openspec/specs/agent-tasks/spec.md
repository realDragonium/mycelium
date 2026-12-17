# agent-tasks Specification

## Purpose
Let outside agents do the model work of an action set to External agent instead of a server model: documentation, documentation planning, audience labelling, ingest, the connect pass and alias discovery as queued tasks for a writer's agent, inside the same boundaries and checks a server run keeps, and Ask as the caller's own agent's research.

## Requirements

### Requirement: Task kinds
The system SHALL queue tasks of kind `documentation`, `document_review`, `documentation_planning`, `plan_review`, `audience_labelling`, `audience_review`, `ingest`, `connect`, `alias_discovery` and `draft_review`. Labelling batches are made when an agent claims, from the statements due then, at the labelling batch size, and a statement in an open batch is not put in another. Plan reviews are queued for profiles whose plan review is `ai` while proposed items wait undecided.

#### Scenario: Labelling batch at claim time
- **WHEN** audience labelling is set to External agent and an agent claims `audience_labelling` work
- **THEN** a batch of due statements no open task holds is queued and leased to that agent

### Requirement: Only real writers claim agent tasks
The system MUST allow `claim_agent_task`, `read_for_agent_task`, `submit_agent_task` and `release_agent_task` only to a real writer or admin; a drafter or reader is refused, and the tools are not listed to them over MCP.

#### Scenario: Drafter claims
- **WHEN** a drafter calls `claim_agent_task(kind="documentation")`
- **THEN** the call is refused with a role error and no task is leased

### Requirement: Leases
Without a task ID the system SHALL lease up to `limit` (0 to 5, default 1) waiting tasks of a kind to the caller for 30 minutes, oldest first, and extend the caller's lease on every task of that kind it already holds on each call; `limit=0` only renews. A task whose lease runs out returns to the queue; `release_agent_task(task_id, reason)` returns one at once. Only the holder of an unexpired lease may read for, submit or release a task.

#### Scenario: Lease expires
- **WHEN** an agent claims a task and makes no call for 30 minutes
- **THEN** the next claim by any writer may receive that task

### Requirement: Claim a specific task
When given a `task_id`, the system SHALL claim or renew only that task of the requested kind. It SHALL NOT generate new work, fall back to another task or change unrelated leases. The usual expiry and retry rules apply to the selected task. A documentation run SHALL identify the currently open task, including a writer returned for changes.

#### Scenario: An agent chooses a newer request
- **WHEN** an agent claims the second of two waiting tasks by ID
- **THEN** the agent receives only the second task and the first stays waiting

#### Scenario: The selected task is unavailable
- **WHEN** an agent names an unknown, completed, wrong-kind or already leased task
- **THEN** the task list is empty and only a matching lease held by the caller is renewed

### Requirement: Cancel a waiting documentation request
The requester with writer access or an admin MAY cancel a waiting external documentation run by ID. The system SHALL close its unfinished writer and review together, record the cancellation as nothing written, and skip automatic retries. It SHALL preserve saved documents and reject cancellation during an active lease.

#### Scenario: An unwanted revision awaits review
- **WHEN** an admin cancels the run before a reviewer claims it
- **THEN** neither task can be claimed, the current revision is unchanged and no automatic retry starts

### Requirement: Task briefs
The system SHALL give each claimed task a `brief` with `instructions` and `input` built by the same code that briefs the server's own model, the `result` description and `result_schema` a submission must match, `read_tools` for documentation, ingest and connect, and for documentation the `guideline_set`, `document_type` and `audience`. The brief MUST NOT contain knowledge the task's audience may not see.

#### Scenario: External profile brief
- **WHEN** a writer claims a documentation task for a profile writing for `external-technical`
- **THEN** the brief names that audience and contains no statement only internal audiences may see

### Requirement: Agent reads stay inside the audience
The system SHALL run `read_for_agent_task(task_id, tool, arguments)` for documentation, ingest and connect tasks, with one of the brief's read tools. A documentation task's reads run inside the audience boundary of its profile, captured again on every read; a statement the audience may not see is not returned.

#### Scenario: Reading an internal statement for an external document
- **WHEN** the agent calls `read_for_agent_task` with `get_statements` for an external statement and an internal-only one
- **THEN** only the external statement is returned and the other is reported missing

### Requirement: Agent documents pass the emit gate
The system MUST refuse a submitted document that is malformed, cites no statements, cites a statement the task's audience may not see, cites a statement neither the brief's opening reads nor this claimant's reads returned, uses internal vocabulary or places media it was not offered. A refusal returns `status` `refused` with `findings` and `retries_left`; after 1 malformed or 3 grounding refusals more, the run is recorded as nothing written.

#### Scenario: Citing an invisible statement
- **WHEN** an agent submits a document whose `statement_ids` include a statement the profile's audience may not see
- **THEN** the submission is refused with a grounding finding naming that statement and nothing is saved

### Requirement: Agent document review
The system SHALL review a grounded agent document against the template and the audience's exposure rules before saving it: by the server's reviewer on the documentation provider when `agent_review` is `server` (the default), or by a `document_review` task when it is `agent`. `agent_review: agent` is accepted only for documentation.

#### Scenario: Server review passes
- **WHEN** review is `server`, the reviewer passes an agent's grounded document and the save succeeds
- **THEN** the submission returns `accepted` and the run reports `document_written`

#### Scenario: An approved document conflicts with a stored page
- **WHEN** the server reviewer passes a new document and saving it would overwrite an existing page
- **THEN** the submission, writing task and run report `failed` and the stored page keeps its original body

### Requirement: Failed reviews return to the writer once
The system SHALL return the writing task to the queue with a failed review's findings once; a second failed review records the run as nothing written with the refused draft.

#### Scenario: First review fails
- **WHEN** the review of an agent's document fails conformance
- **THEN** the writing task is waiting again and its next claim carries the review's findings

### Requirement: Agent plans are filtered as a model's are
The system SHALL keep an agent's documentation plan as it keeps a model's: items citing statements the profile's audience may not see, using templates the profile lacks or naming documents it does not own are dropped, with the overview read again at submission. A malformed proposal is refused with findings, up to 2 times before the plan fails.

#### Scenario: Valid agent plan
- **WHEN** documentation planning is set to External agent and an agent submits a well-formed proposal
- **THEN** the plan's outcome is `planned` and its kept items are shown for review

### Requirement: Agent labels are validated
The system MUST refuse an agent's labelling result that labels a statement outside the batch, labels one twice, leaves one unlabelled, names an audience id that is not live or gives an empty reason; after 2 refusals more, the batch's statements are recorded as a labelling failure.

#### Scenario: Unknown audience
- **WHEN** an agent labels a statement with an audience id that does not exist
- **THEN** the submission is refused with a labels finding and no label is stored

### Requirement: Agent labels are stored as the labeller's
The system SHALL store accepted agent labels as the server labeller's are stored, including holding new external grants for confirmation when that setting is on, and MUST NOT label a statement whose text changed since it was batched.

#### Scenario: Valid labels
- **WHEN** an agent labels every statement of its batch with live audiences and reasons
- **THEN** the submission returns `accepted` and the labels are stored

### Requirement: Task state is visible
The system SHALL show an open or finished task beside what it serves: documentation runs and plan summaries carry `agent_task` (status `waiting`, `claimed`, `in_review`, `done` or `failed`, holder, lease end, failures, last findings and release reason), and `GET /api/audiences/labelling` reports `external_agent` and the open labelling tasks.

#### Scenario: Claimed run
- **WHEN** a writer has claimed the task of a waiting run
- **THEN** `get_documentation_run` returns `agent_task` with status `claimed` and that writer as holder

### Requirement: Agent tasks persist
The system SHALL store agent tasks in the drafts database, include them in documentation archives, and keep a run or plan waiting for an agent unfailed across a restart.

#### Scenario: Restart while waiting
- **WHEN** the server restarts while a documentation run is `waiting_for_agent`
- **THEN** the run is still `waiting_for_agent` and its task can be claimed

### Requirement: Queued ingest, connect and alias scans
While its action is set to External agent, the system SHALL answer `ingest`, `connect_statements` and an alias scan at once without calling a model: `ingest` and `connect_statements` return `outcome` `waiting_for_agent` with `agent_task`, and the scan returns no suggestions with `agent_task`.

#### Scenario: Ingest queued
- **WHEN** ingest is set to External agent and a writer calls `ingest` with text
- **THEN** the response has `outcome` `waiting_for_agent` and an `agent_task` an agent can claim as kind `ingest`

### Requirement: Agent drafts pass the ingest emit gate
The system MUST check an `ingest` or `connect` submission with the loop's emit gate: the reading floor counted from this claimant's `read_for_agent_task` reads, the ledger and coverage checks, then the same screening, validation and draft assembly. A floor or ledger refusal returns a `floor` finding; after 3, the submission is kept as a degraded draft.

#### Scenario: Submitting before reading
- **WHEN** an agent submits an ingest draft without having made a reconcile read and a later search
- **THEN** the submission is refused with a `floor` finding and no draft is created

### Requirement: Agent connect runs are recorded
The system SHALL record a finished `connect` task as a server connect run is recorded: what it looked at, rephrase gaps and submission of its draft. A statement an open `connect` task holds MUST NOT be offered by "connect next".

#### Scenario: Waiting connect batch
- **WHEN** a connect task for a statement is waiting for an agent
- **THEN** the knowledge-health "connect next" list does not offer that statement

### Requirement: Agent aliases quote the selection
The system MUST refuse an `alias_discovery` submission whose evidence names a statement outside the scan's selection, with an `evidence` finding, and SHALL keep accepted suggestions as the model's are, in a submitted draft by whoever started the scan. A change of names since the scan fails the task.

#### Scenario: Evidence from another statement
- **WHEN** an agent proposes an alias quoting a statement the scan did not select
- **THEN** the submission is refused with an `evidence` finding and no draft is created

### Requirement: Following queued work
The system SHALL let whoever queued a task, or an admin, call `get_agent_task(task_id)` for its status, findings, failures and, once done, its `result` (such as the draft it made); any other caller is told the task does not exist.

#### Scenario: Requester follows an ingest
- **WHEN** the writer who called `ingest` asks for its task after an agent's draft was accepted
- **THEN** the task is `done` and its `result` names the created draft

### Requirement: External agent for every model action
The system SHALL let an admin set any model action to External agent (`external_agent: true` on `PATCH /api/model-settings/{action}`, or on `PATCH /api/draft-review/settings` for draft review), after which its model work is queued as agent tasks, or for `ask` done by the caller's own agent, instead of calling a provider. `GET /api/model-settings` reports `external_agent` and `agent_review` per action.

#### Scenario: Documentation set to External agent
- **WHEN** documentation is set to External agent and a writer requests a document without a `provider`
- **THEN** the run is created with provider `agent` and `status` `waiting_for_agent`, and no model is called to write it

#### Scenario: Draft review set to External agent
- **WHEN** draft review is set to External agent and a draft is submitted
- **THEN** its review run has provider `agent`, stays `running`, and a `draft_review` task waits; no model is called

### Requirement: Agent draft review briefs
The system SHALL brief a claimed `draft_review` task, at claim time, with the internal reviewer's system prompt and context for each part of the draft, the draft's previous review with its suggested corrections, the review mode and `auto_apply`, and SHALL take `{parts: [assessment, ...]}`, one assessment per part in the internal reviewer's shape. A draft the server refuses without a review SHALL get no brief and a rejection as Final refusals under an external reviewer describes.

#### Scenario: Re-reviewing held corrections
- **WHEN** an agent claims the review of a draft whose previous review was held with corrections
- **THEN** the brief's `earlier_review` carries that review and its corrections

#### Scenario: Refused draft with final refusals on
- **WHEN** `reject_refused` is on and an agent claims the review of a draft holding an operation review does not support
- **THEN** the claim returns no task and the draft is rejected by that agent

### Requirement: Agent draft review verdicts
The system SHALL validate a `draft_review` submission as the internal reviewer's assessment and corrections, refusing it with findings up to 2 times, and SHALL then act on it exactly as on the internal reviewer's assessment, with the claiming agent's principal as the reviewer.

#### Scenario: Approve with corrections under auto-apply
- **WHEN** draft review is External agent in `auto-apply` with `auto_apply: with_corrections` and an agent submits `changes_suggested` with a valid correction
- **THEN** the correction is made, the draft is applied, and the recorded review names the agent's principal

#### Scenario: Inconsistent verdict
- **WHEN** an agent submits `changes_suggested` with no corrections
- **THEN** the submission is `refused` with a finding and the run keeps waiting

#### Scenario: Review-only
- **WHEN** the mode is `review-only` and an agent submits `good`
- **THEN** the draft stays submitted with an advisory assessment and no review record

### Requirement: Embeddings keep their model
The system SHALL never use agents for embeddings. Ask MUST NOT be queued as an agent task.

#### Scenario: Ask set to External agent
- **WHEN** Ask is set to External agent and a caller asks a question
- **THEN** no agent task is queued

### Requirement: Agent plan reviews decide every item
The system SHALL brief a `plan_review` task with the profile's audience, templates and documents and each item still proposed with the statements it draws on that the audience may see, and SHALL keep a submission only when it decides every briefed item exactly once (`approve` or `dismiss`, with a reason); a missing, repeated or unknown item is refused with findings, and after 2 refusals the task fails and its items wait for a person.

#### Scenario: An item left out
- **WHEN** an agent submits decisions for one of a review's two items
- **THEN** the submission is refused with a finding naming the undecided item

#### Scenario: A person decided meanwhile
- **WHEN** a person dismisses an item after the review was briefed and the agent approves it
- **THEN** the item stays dismissed and no run starts for it

### Requirement: Grant review batches
The system SHALL make `audience_review` batches when an agent claims, from the waiting external grants then, at the labelling batch size, and SHALL not put a grant in an open batch into another.

#### Scenario: Grant review batch at claim time
- **WHEN** audience labelling is set to External agent, AI grant review is on and an agent claims `audience_review` work
- **THEN** a batch of waiting grants is queued and leased to that agent

### Requirement: Label review batches
The system SHALL make `audience_review` batches of one subject each (waiting grants, edited curator labels or kept grants) at the labelling batch size, carrying the subject in the task state, and SHALL take a decision per statement (`statement_id`, `decision` `confirm` or `reject`, `reason`) for label and kept-grant batches. Task state saved before subjects existed SHALL read as a waiting-grant batch.

#### Scenario: Edited curator label batch
- **WHEN** `ai_label_decisions` is on, labelling is External agent and an agent claims `audience_review`
- **THEN** the task names the edited curator labels it holds and takes one decision per statement

### Requirement: Agent plans over several calls
The system SHALL queue each further call of a plan allowed more than one planning call as its own `documentation_planning` task for the same plan, which any agent may claim, briefed with the next batch of uncovered statements and the items earlier calls kept as `already_proposed`; the submission that leaves no statement unoffered, or uses the last call, finishes the plan with the items of every call.

#### Scenario: Second planning task
- **WHEN** an agent's proposal is kept for the first of two allowed calls while uncovered statements remain unoffered
- **THEN** the task closes saying another task places the rest, and a new `documentation_planning` task for the same plan waits, listing the kept items as `already_proposed`

### Requirement: Documentation briefs carry the profile
The system SHALL include in every `documentation`, `document_review`, `documentation_planning` and `plan_review` brief a `profile` with the writing profile's name, revision, audience (id, name, scope and description), guidance, disclosure rules, templates (only the chosen one for a document), maintenance, planning, plan review and delivery policies and destinations.

#### Scenario: Review brief
- **WHEN** an agent claims a `document_review` task for a profile writing for `external-technical`
- **THEN** its brief's `profile` holds that profile's guidance, disclosure rules, the document's template and the audience's description

### Requirement: Release limit
The system SHALL count each lease that runs out and each `release_agent_task` toward the task's `releases`, keeping the latest reason as `release_reason` for the next claimant. Once a task was released more often than `task_release_retries` (Automation limits, default 2), the system SHALL fail it with the reason and the count, and close what it served as when its work fails.

#### Scenario: Lease runs out past the limit
- **WHEN** `task_release_retries` is 0 and the lease of a documentation run's task runs out
- **THEN** the task is `failed` with a reason naming the expired claim, and the run wrote nothing

#### Scenario: Give-back keeps its reason
- **WHEN** an agent gives a task back with a reason and the task is within its limit
- **THEN** the next claimant receives the task with that `release_reason` and `releases` 1

### Requirement: Review tasks are open to the maker's account
The system SHALL offer a `document_review`, `plan_review`, `draft_review` or `audience_review` task to any real writer or admin, including the principal that submitted the document, made the plan, created the draft, or labelled the grants or set the curator label under review, and SHALL act on that principal's submission as on any other reviewer's. A claim SHALL carry no `note`.

#### Scenario: The writer's account reviews its document
- **WHEN** documentation review is set to `agent`, writer A's submission returned `in_review` and A claims `document_review`
- **THEN** A is given the review, and A's passing review saves the document

#### Scenario: The planner's account reviews its plan
- **WHEN** agent A made a plan for a profile whose plan review is `ai`, and A claims `plan_review` and decides every item
- **THEN** the approved items start their runs and each decision names A as the reviewer

#### Scenario: The creator's account reviews its draft
- **WHEN** draft review runs on an external agent in `auto-apply`, writer A submitted a draft, and A claims its `draft_review` and approves it
- **THEN** the draft is approved and applied with A as the reviewer

#### Scenario: The labeller's account reviews its grants
- **WHEN** agent A labelled the waiting external grants and A claims `audience_review` and decides each
- **THEN** each confirmation and rejection is recorded with A as the one who decided

### Requirement: Agent documents carry flows and concept links
The system SHALL list `preview_flow` among a `documentation` task's `read_tools`, served through `read_for_agent_task` inside the task's audience, and SHALL accept `flows` in a `documentation` submission, drawing, checking and storing them and resolving the body's concept links as for a server run. A refusal SHALL name every problem with the flows at once.

#### Scenario: An agent places a flow
- **WHEN** an agent previews a flow with `read_for_agent_task`, submits it in `flows` and places it in the body
- **THEN** the submission is accepted and the saved document holds the drawn flow

### Requirement: Agent results name unmatched links and reviews show flows
The `message` of an accepted or `in_review` documentation result SHALL name concept links that matched no concept. A `document_review` task's brief SHALL show what each placed flow draws.

#### Scenario: An unmatched link
- **WHEN** an agent's accepted document holds `[[Ledgr]]`, which matches no concept
- **THEN** the result's `message` names `[[Ledgr]]` as reading as plain text

#### Scenario: Reviewing an agent's flow
- **WHEN** an agent claims the `document_review` task of a document that places a flow
- **THEN** the brief's input lists that flow's steps as text

### Requirement: A returned submission comes back with the document
The system SHALL, when a `documentation` submission is refused or its review sends the document back, add to the task's brief the title and body last submitted, the flows submitted with their drawings where they could be drawn, the statement ids it cited, and the findings, with the instruction to revise that text instead of starting over. The brief of a task that revises a saved document SHALL hold the document's current text, flows and cited statement ids.

#### Scenario: Sent back by review
- **WHEN** an agent's document with one flow is refused by its review and an agent claims the task again
- **THEN** the brief holds the submitted body, the flow's definition and steps, the cited statement ids and the review's findings

#### Scenario: Refused at submission
- **WHEN** a submission is refused for a flow that is never placed and the agent reads the task again
- **THEN** the brief holds the body it submitted and the refusal as a finding
