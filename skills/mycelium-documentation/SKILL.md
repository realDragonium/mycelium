---
name: mycelium-documentation
description: Write, translate, revise and maintain Mycelium documents from the knowledge base. The server or external agents write and review them. This skill helps choose the writing profile, document type and concept anchor, starts runs with request_documentation or revise_document, follows them with get_documentation_run, retries refused runs with the review's notes, brings out-of-date documents current, and works the documentation plan (which documents a profile's audience needs). Use when someone asks for a knowledge-base article, how-to, reference or troubleshooting page from product knowledge, or to update, retry, plan or record the confirmed deployment of such documents. Needs a real writer or admin connection to start runs.
---

# Documents from a Mycelium server

Start runs and follow their results. When the instance uses external agents,
work the writing and review tasks with `mycelium-agent-tasks`. Write only
from audience-scoped task reads and use a separate session for review.
Fill missing facts in the knowledge base first.

## Before you start

- Starting runs (`request_documentation`, `revise_document`) needs a **real**
  writer or admin. A drafter or reader sees neither; say so and stop.
  Readers can still follow runs and read documents.
- Several steps below are HTTP routes, not MCP tools. Call them with the same
  base URL and a bearer token for a real writer
  (`-H "Authorization: Bearer $MYCELIUM_TOKEN"`). When you have no token, the
  same action is a button in **Documents** (`#/documentation`); tell the
  operator which.
- Check `list_documentation(kind="options")`. With `default_provider="agent"`
  and `agent_review="agent"`, writing and review need no server model or
  key. Setting only `provider="agent"` can still incur paid review calls.
  Server model runs count against the active limit. A queued run starts by
  itself when a slot opens.

## Choose profile, type and anchor

- **Profile** (`guideline_set`) decides the guidance, the templates and the
  **audience** the document is for, which decides what it may draw on.
  `list_writing_profiles` lists them with `effective_audience`, templates,
  `ready` and `issues`; `get_writing_profile(name)` returns one in full,
  with the description of the audience it writes for. Pass one when the
  request or the operator names it, or when one profile's audience is
  plainly the reader the request describes; otherwise the run chooses among
  the ready profiles. The profiles are the instance's own: read them rather
  than assuming what a name means. A fresh instance has none until someone
  creates one.
- **Type** (`document_type`) is a template of that profile; the profile
  names them. Pass it when the request makes plain which template fits;
  otherwise the run chooses.
- **Anchor** (`anchor_entity_id`) names the one concept the document is
  about, found with `search_entities` / `list_entities`. With a profile and
  a type, it gives the document a stable identity: a later request for the
  same concept, profile, type and locale revises that document. Anchor every document that is about one concept; leave it out for
  a document that spans several.

Without an anchor, `request_documentation` always creates a new document. To
change an existing one, revise it.

## Write a new document

1. Look for an existing document on the topic:
   `list_documentation(kind="documents")`. If one exists, revise it instead.
2. Write the prompt: the topic, who reads it and what they need to do or
   understand. Do not paste guidance or templates; the profile has them.
3. `request_documentation(prompt=…, guideline_set=…, document_type=…,
   anchor_entity_id=…)` with only the parts you chose. It returns the run.
4. Follow the run (below).

## Translate and maintain locales

1. Call `list_documentation(requested_locales=["en-GB","nl-NL"])` with the
   requested languages. Match articles by `group_id` and check `missing_locales`.
   For the first document, pass `locale` or use the profile default.
2. For a missing locale, choose the intended source in that group. Read
   `get_generated_document(document_id)`. Call
   `request_documentation(prompt="Translate the article", locale="nl-NL",
   source_document_id=source_id, source_revision=current_revision)`.
   Omit the anchor, profile and template. Any locale can be the source.
3. For `translation_outdated=true`, inspect the pinned source version with
   `get_document_history(document_id=source_id, revision=source_revision)`.
   Read each subsequent revision through `source_current_revision` with
   `diff=true` to compare bodies. Check the full versions for title or flow changes.
4. Refresh with `revise_document(document_id=translation_id,
   expected_revision=translation_revision, prompt="Update the translation",
   source_document_id=source_id, source_revision=reviewed_source_revision)`.
   Omit the source pair for an independent edit. `update_sources=true` addresses
   knowledge changes separately. Follow each run through review.

## Follow a run

Poll `get_documentation_run(run_id)` until `status` is neither `queued` nor
`running`. Runs take several minutes; poll every minute or so, not faster.
`waiting_for_agent` means documentation is set to External agent: the run
waits until an outside agent claims and writes it (`agent_task` shows who
holds it). When assigned this work, use `mycelium-agent-tasks` with
`claim_agent_task(kind=agent_task.kind, task_id=agent_task.id)`. Refresh
the run after writing or review to get the next task ID. Otherwise
report the pending task.

If asked to stop a waiting external request, call
`cancel_documentation_run(run_id)` as its requester or an admin. This closes
writing and review without automatic retries and leaves saved documents intact.
A claimed task must first finish or lose its lease.

`summary` reports what the run is doing while it runs, then its turns,
tokens, the statements it retrieved and cited, and the gaps it filed.

| `status` | Report |
|---|---|
| `document_written` | `get_generated_document(document_id)`: title, id, `current_revision`, audience, and the body or a summary of a long one |
| `nothing_written` | `error`. When the review refused the document, `summary.review_findings` lists the failed findings and `draft_title` / `draft_body` hold the refused text; summarize the findings against it |
| `failed` | `error` |
| `document_superseded` | a later run replaced this document; follow that one |

Facts the knowledge base could not supply are filed as knowledge gaps during
the run. Name them so the operator can fill them in the knowledge base (the
`mycelium-draft` or `mycelium-authoring` skill) before the next run.

## Retry

`retryable` on the run says whether it can start again as it was: it wrote
nothing.

- **Retry**: `retry_documentation(run_id=…)` starts the same request again. Use it after a
  failure that has gone away (a provider error, a limit since raised).
- **Retry with notes**: `with_review_notes=True` briefs the new writer
  with the review's findings. Use it when the review refused the document for
  something the writer can fix. The notes go to the writer only; the next
  review judges the unchanged request. The new run lists them in
  `review_notes`.

Do not retry a refusal caused by missing knowledge: fill the gap first.

A profile whose `recovery` is `ai` retries failed runs itself, with the notes
when the review refused them, a bounded number of times. The run then shows
`retry_of`, `attempt` and, once it gave up, `recovery: gave_up` with
`recovery_note`. Do not retry such a run in parallel; retry it only after it
gave up, and only on the operator's word.

## Revise a document

1. `get_generated_document(document_id)` for `current_revision`, `stale` and
   `pull_request`.
2. `revise_document(document_id, expected_revision=<current_revision>,
   prompt=<the change>)`.
3. Follow the run. If another revision landed first, the call is refused:
   read the document again and retry once with the new revision.

**Out of date.** When `stale.status` is `out_of_date`, statements the
document cites were edited, deleted, merged away or are no longer visible to
its audience; `stale.changes` shows old and new text. Revise with
`update_sources=true` (no prompt needed) to brief the run with exactly those
changes. `stale.flow_changes` lists the steps of a placed flow that changed
(a step added or removed, a condition changed); the same revision redraws it.

**Concept links and flows.** A document's `concept_links` and `flows` are
what its body's `[[Name]]` links matched and what each placed flow draws.
Write them only within the assigned writing task.

**Edited on GitHub.** Publishing is one-way: a revision always starts from
Mycelium's text, and a publish overwrites the file on GitHub, including
changes made there by hand. Tell the operator to change the statements or ask
for a revision instead of editing the file.

## Plan which documents an audience needs

The planner proposes documents for one profile's audience; nothing is
written until an item is approved (`docs/DOCUMENTATION_PLANNING.md`).

1. `get_documentation_plan(guideline_set)` shows the latest plan:
   `items` (each `create` or `update`, with title, type, concept, rationale,
   priority and the statements it would draw on), `stale` (out-of-date
   documents), `coverage` (concepts with many visible statements and no
   document), `uncovered_statements` and `uncovered` (statements the
   audience may see that no document of the profile cites), and
   `replan_hint` when enough new knowledge became visible. `recovery_note`,
   an item's `given_up`, `start_error` and `review.failures` say what failed AI work
   was retried or given up, and why.
2. To plan again, call `request_documentation_plan(guideline_set)`: one model call (up
   to the planning-calls limit for a large backlog), or a
   `documentation_planning` task per call for an agent while planning is set
   to External agent. Each plan is offered a batch of the uncovered statements and
   places them in updates of existing documents or in new ones; approving
   such an update briefs its revision with the statements to add. Re-planning
   is manual unless the profile's `planning` policy is `propose` or `write`
   (see Maintenance).
3. Present the items to the operator with your view of each. Approving starts
   a documentation run per item, so the operator decides which. A profile
   whose `plan_review` is `ai` has an AI reviewer decide them instead: each
   item then carries `review` with the decision and reason, and approved
   ones start within the limits. Do not approve or dismiss around it unless
   the operator asks.
4. Approve the chosen ones with `decide_documentation_plan` and
   `{"action": "approve", "item_ids": […]}`, at most `approve_batch` at a
   time; each result carries its run or the reason it could not start.
   Follow the runs as above. `retry_documentation(item_id=…)` restarts an
   item whose run wrote nothing; `{"action": "dismiss_item", "item_id"}`
   drops a proposal so later plans do not offer it again,
   `{"action": "dismiss_uncovered", "guideline_set", "statement_id"}` stops a
   statement the profile should never document counting as uncovered,
   `"restore_uncovered"` undoes that (the plan's `dismissed_uncovered` lists
   them), and `{"action": "dismiss_stale", "guideline_set", "document_id",
   "revision"}` says an out-of-date document needs no update. Dismiss or
   restore only on the operator's word.

## Maintenance

Each profile has a maintenance policy: `manual` (out-of-date documents wait
for a revision), `propose` (they become update items in the plan) or
`auto-revise` (the server revises them itself, after a quiet period and up to
a daily cap). `list_documentation(kind="maintenance")` lists what it revised and
what waits on a person: a proposal to approve, a pull request to merge, a
document still out of date. Report those; revise the ones the operator asks
for.

A profile's planning policy covers statements no document cites: `off`
(the default) waits for someone to plan, `propose` plans by itself once
enough of them were offered to no plan and leaves the items for approval,
and `write` also starts the items' runs within the batch and active-run
limits.

A profile's `recovery` policy says who recovers failed AI work: `person` (the
default) or `ai`, which retries failed plans, plan reviews, items that could
not start, runs that wrote nothing and automatic publications, each up to
its own retries limit, then gives up with a reason. Given-up work is not
started again automatically, and automatic plans do not propose a given-up
or dismissed item again. Report what gave up.

## Put a document on the website

A website whose project holds only the design shows the documents that have a
page path. After a new document passes review, call `set_website_page` with a
`path` in the section of related documents (see `website_page` in
`list_documentation`), a one-line `description` in its language and
`website_page_version` as `expected_version`. Do the same for each
translation with the same path and position. An administrator then builds,
reviews and confirms the website; saving a page publishes nothing.

## Record a confirmed deployment

When an administrator publishes a website built from website pages, Mycelium
saves each document's URL and revision itself, and clears them for pages it
took down. Do not record those, and do not ask whether to. The exceptions are a
writing profile with several website destinations, and a document the review
named as having no page in its language: record that one after confirming its
page is live.

For any other deployment, only after confirming the page went live, use a real writer or
admin connection to call `record_document_publication(document_id, url, revision, expected_publication_version)`.
Use the document ID and exact revision from the deployment, even for a
rollback or URL change. Read `publication_version` from
`list_documentation(kind="documents")` for the expected version. Supply a
stable HTTP(S) URL without secrets. For a confirmed withdrawal, pass null
for both `url` and `revision`.

Retry with identical arguments. On conflict, check the actual deployment
again before replacing someone else's report. Writing, review, opening a PR
and merging it never establish that the page went live. The tool only saves
the report and needs no model key.

## Not here

- **Publishing** a document as a GitHub pull request: call
  `deliver_document(document_id, destination, expected_revision)` only when
  the operator asked and the document's writing profile's `delivery` is
  `agents` or `auto`; otherwise the call is refused, and the operator publishes
  from the document (**Create / update GitHub PR**). Under `auto` the server
  publishes every reviewed revision itself; do not deliver it again. A profile
  that names its destinations (`destinations` in the profile listing)
  publishes only there; pick one of those. Merging the pull request is
  the destination repository's decision, never yours. A document whose body
  holds a concept link or a flow is not delivered to GitHub.
- **A website of a profile's pages.** An administrator downloads it under
  **Download as a website** on the profile in **Settings → Documentation**,
  from `GET /api/documentation/sites/{guideline_set}` with an admin token, or with
  `mycelium docs-site --profile <name> --out <dir>` on the server. There is
  no MCP tool for it.
- **Missing facts.** Fill them in the knowledge base, then run the request
  again.
- **Server unavailable.** Report it. Do not write the document by hand.
