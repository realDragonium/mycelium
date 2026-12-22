"""Documentation entry points: requesting, revising, reading and delivering documents.

A documentation run turns substrate knowledge into a human-facing document. It
is a projection, never evidence, so nothing here writes the substrate.
`request_documentation` and `revise_document` start a background run and
return its id; `request_documentation_plan` plans which documents a writing
profile needs; `deliver_document` hands a finished document to a configured
destination, such as a GitHub pull request, for an agent whose profile lets
agents deliver.
"""

from __future__ import annotations

import json as _json
import sqlite3
from typing import Any, Literal

from pydantic import StrictInt

from .. import documentation_plan_view, locales, product_settings, store
from ..docs_store import RunFilter
from ..documentation_plan_view import PlanSummary, PlanView
from ..require import require
from ..runtime import db, drafts_db, prompts_db
from .registry import tool


def _check_guideline_selection(
    guideline_set: str | None, document_type: str | None
) -> None:
    """Refuse a guideline set, or a document type within one, that nothing is
    stored under.

    Sets are not a registry to consult: they are prompt-store rows named
    `<set>/<slot>` (docs/GUIDELINE_SETS.md), so "does this set exist" is "are
    there live rows with that prefix" — answered from the same listing that
    names the alternatives back to the caller.

    A document type is only checkable once a set is named, since the template
    is a row of that set. Named together, both are checked here rather than
    left to fail deep inside a background run whose only report is an `error`
    column read minutes later.

    The listing comes from `guidelines.catalogue`, which is also what the
    generation loop resolves against — so a request this refuses is exactly a
    request the run could not have written, and vice versa.
    """
    from .. import guidelines

    if guideline_set is None:
        return

    catalogue = guidelines.catalogue(prompts_db())
    if guideline_set not in catalogue:
        raise ValueError(
            f"unknown guideline set '{guideline_set}'; configured: {sorted(catalogue)}"
        )
    if document_type is None:
        return
    available = catalogue[guideline_set]
    if document_type not in available:
        raise ValueError(
            f"guideline set '{guideline_set}' has no template for document type "
            f"'{document_type}'; available: {available}"
        )


def _optional_name(value: str | None) -> str | None:
    """A caller-supplied optional name, normalized: blank is not a name."""
    return value.strip() or None if value is not None else None


@tool(role="writer", real_role=True)
def request_documentation(
    prompt: str,
    guideline_set: str | None = None,
    document_type: str | None = None,
    provider: Literal["claude", "openai", "agent"] | None = None,
    anchor_entity_id: str | None = None,
    request_id: str | None = None,
    locale: locales.Locale | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
) -> dict[str, object]:
    """Request a background documentation run: generate one document from
    `prompt` and store it as a generated document.

    Writers and admins only — `real_role`, so the drafter equivalence does not
    apply. A drafter clears write gates because the wrapper redirects their
    writes onto a reviewable draft, and this tool sits outside that machinery:
    what it produces lands live and is served to readers as it stands.

    Reuse request_id to recover the same run after a lost response.

    Returns immediately with the serialized run row: `status` "running", or
    "queued" with its `queue_position` (1 starts next) when the saved
    documentation active-run limit (default 2) is full; poll `get_documentation_run(run_id)` for the outcome and
    `get_generated_document(document_id)` for what it wrote. `guideline_set`
    picks the writing guidance (see `list_prompt_texts(type="guideline-set")`)
    and `document_type` the template within it; left out, they stay null on
    the row and the run resolves them. Raises when `guideline_set` is
    unknown, when `document_type` is not one that set can write, or when
    `prompt` is blank or longer than the saved prompt length limit.
    `provider` selects claude, openai or agent (an external agent claims the
    run with claim_agent_task); omitted uses saved documentation settings
    (default claude). The configured model is captured for writing and review.
    Check list_documentation(kind="options") for model choices and agent_review.
    For no provider calls, use provider="agent" with agent_review="agent".
    `anchor_entity_id` names the entity the document is about. With
    `guideline_set` and `document_type` (both required alongside it) it is the
    identity within a locale. A repeat revises that locale only.
    Locale defaults to the profile language. To add a translation pass locale
    (e.g. nl-NL), source_document_id and source_revision. The translation
    inherits the source profile, template and concept. Omit the anchor.
    Use revise_document for a locale that already exists.
    Returns {run row: id, prompt, guideline_set, document_type, provider, model, status,
    created_at, created_by, started_at, finished_at, outcome, document_id,
    error}."""
    from .. import auth, doc_runs, docs_store

    principal = auth.current_principal.get()
    created_by = principal.id if principal is not None else None
    request = docs_store.run_request(
        created_by,
        request_id,
        "generate",
        prompt,
        guideline_set,
        document_type,
        provider,
        anchor_entity_id,
        locale=locale,
        source_document_id=source_document_id,
        source_revision=source_revision,
    )
    if prior := docs_store.prior_run(drafts_db(), request):
        return docs_store.serialize_run(
            require(docs_store.get_run(drafts_db(), prior), "prior run")
        )
    text = prompt.strip()
    if not text:
        raise ValueError("prompt is required")
    max_chars = product_settings.get(product_settings.DocgenSettings).max_prompt_chars
    if len(text) > max_chars:
        raise ValueError(
            f"prompt is {len(text)} characters; the limit is {max_chars} "
            "(documentation prompt limit)"
        )

    guideline_set = _optional_name(guideline_set)
    document_type = _optional_name(document_type)
    _check_guideline_selection(guideline_set, document_type)
    anchor_entity_id = _optional_name(anchor_entity_id)
    if anchor_entity_id is not None and (
        store.get_entity_by_id(db(), anchor_entity_id) is None
    ):
        raise ValueError(f"anchor entity not found: {anchor_entity_id}")

    run_id = doc_runs.start_run(
        request=request,
        prompt=text,
        guideline_set=guideline_set,
        document_type=document_type,
        created_by=created_by,
        conn=drafts_db(),
        provider=provider,
        anchor_entity_id=anchor_entity_id,
        locale=locale,
        source_document_id=source_document_id,
        source_revision=source_revision,
    )
    row = require(
        docs_store.get_run(drafts_db(), run_id), "documentation run just created"
    )
    return docs_store.serialize_run(row)


@tool(role="writer", real_role=True)
def revise_document(
    document_id: str,
    expected_revision: int,
    prompt: str = "",
    provider: Literal["claude", "openai", "agent"] | None = None,
    update_sources: bool = False,
    request_id: str | None = None,
    locale: locales.Locale | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
) -> dict[str, object]:
    """Iterate on exactly the selected internal document version.

    `update_sources` brings an out-of-date document (see `stale` on
    get_generated_document) up to date: the run is briefed with the cited
    statements that changed, after any `prompt`, which may then be blank.
    To refresh a translation, pass source_document_id and source_revision
    from another locale in the group. Otherwise the previous source is kept.
    Locale can be set for a document with no recorded language.
    Reuse request_id for the same revision request after a lost response.
    Returns the serialized run row."""
    from .. import auth, doc_runs, docs_store, document_freshness

    principal = auth.current_principal.get()
    created_by = principal.id if principal is not None else None
    request = docs_store.run_request(
        created_by,
        request_id,
        "revise",
        document_id,
        expected_revision,
        prompt,
        provider,
        update_sources,
        locale=locale,
        source_document_id=source_document_id,
        source_revision=source_revision,
    )
    if prior := docs_store.prior_run(drafts_db(), request):
        return docs_store.serialize_run(
            require(docs_store.get_run(drafts_db(), prior), "prior run")
        )
    text = prompt.strip()
    if not text and not update_sources:
        raise ValueError("prompt is required")
    if (
        len(text)
        > product_settings.get(product_settings.DocgenSettings).max_prompt_chars
    ):
        raise ValueError(
            "The revision instructions exceed the documentation prompt limit."
        )
    row = docs_store.require_revision(drafts_db(), document_id, expected_revision)
    _check_guideline_selection(str(row["guideline_set"]), str(row["document_type"]))
    if update_sources:
        freshness = document_freshness.for_documents(drafts_db(), db, [document_id])[
            document_id
        ]
        if freshness.status != "out_of_date":
            raise ValueError("Nothing this document cites or shows changed.")
        brief = document_freshness.revision_brief(
            freshness.changes, freshness.media_changes, freshness.flow_changes
        )
        text = f"{text}\n\n{brief}" if text else brief
    run_id = doc_runs.start_run(
        request=request,
        prompt=text,
        guideline_set=str(row["guideline_set"]),
        document_type=str(row["document_type"]),
        created_by=created_by,
        conn=drafts_db(),
        provider=provider,
        target_document_id=document_id,
        locale=locale,
        source_document_id=source_document_id,
        source_revision=source_revision,
        expected_revision=expected_revision,
    )
    return docs_store.serialize_run(
        require(docs_store.get_run(drafts_db(), run_id), "new documentation run")
    )


def _retry_refusal(row: sqlite3.Row) -> str | None:
    if row["outcome"] not in ("nothing_written", "failed"):
        return "Only a run that wrote nothing can be retried."
    return None


def retry_documentation_run(
    run_id: str, *, with_review_notes: bool = False, automatic: bool = False
) -> dict[str, object]:
    """Start a run that wrote nothing again: the same request, profile, type
    and concept, or a revision of the same document. `with_review_notes`
    briefs the writer with what the refusing review found; the request text
    the next review reads stays as it was. The plan item or automatic
    revision that followed the run follows the retry. `automatic` counts the
    retry against the profile's recovery attempts; a person's retry starts
    the count again."""
    from .. import auth, doc_runs, docs_store

    row = docs_store.get_run(drafts_db(), run_id)
    if row is None:
        raise LookupError(f"documentation run not found: {run_id}")
    if replacement := docs_store.prior_run(drafts_db(), retry_of=run_id):
        return docs_store.serialize_run(
            require(docs_store.get_run(drafts_db(), replacement), "replacement run")
        )
    refusal = _retry_refusal(row)
    if refusal is not None:
        raise ValueError(refusal)
    summary = _json.loads(row["summary"]) if row["summary"] else {}
    notes = summary.get("review_findings") or [] if with_review_notes else []
    if with_review_notes and not notes:
        raise ValueError("This run has no review notes to retry with.")
    if row["guideline_set"] and row["document_type"]:
        _check_guideline_selection(str(row["guideline_set"]), str(row["document_type"]))
    # An anchored run finds its concept's document afresh, at its current
    # revision; any other revision run retries the revision it started from.
    anchored = row["anchor_entity_id"] is not None
    principal = auth.current_principal.get()
    new_id = doc_runs.start_run(
        prompt=str(row["prompt"]),
        guideline_set=row["guideline_set"],
        document_type=row["document_type"],
        created_by=principal.id if principal is not None else None,
        conn=drafts_db(),
        provider=row["provider"],
        target_document_id=None if anchored else row["target_document_id"],
        expected_revision=None if anchored else row["target_revision"],
        anchor_entity_id=row["anchor_entity_id"],
        review_notes=notes,
        retry_of=run_id,
        locale=row["locale"],
        source_document_id=row["source_document_id"],
        source_revision=row["source_revision"],
        attempt=int(row["attempt"]) + 1 if automatic else 0,
    )
    return docs_store.serialize_run(
        require(docs_store.get_run(drafts_db(), new_id), "new documentation run")
    )


@tool(role="reader")
def list_document_revisions(document_id: str) -> dict[str, object]:
    """List the stored versions of a document, newest first, without bodies."""
    from .. import docs_store

    if docs_store.get_document(drafts_db(), document_id) is None:
        raise ValueError("generated document not found")
    return {
        "revisions": [
            docs_store.serialize_revision(row, include_body=False)
            for row in docs_store.list_revisions(drafts_db(), document_id)
        ]
    }


@tool(role="reader")
def get_document_revision(document_id: str, revision: int) -> dict[str, object]:
    """Read an immutable version with grounding, review and generation
    backlink, and the `concept_links` and `flows` stored for its body."""
    from .. import docs_store

    row = docs_store.get_revision(drafts_db(), document_id, revision)
    if row is None:
        raise ValueError("generated document revision not found")
    result = docs_store.serialize_revision(row)
    delivery = (
        drafts_db()
        .execute(
            "SELECT destination, target, path, reference, content_revision, created_at "
            "FROM generated_document_deliveries WHERE document_id = ? AND revision = ?",
            (document_id, revision),
        )
        .fetchone()
    )
    result["delivery"] = (
        None
        if delivery is None
        else {
            "destination": delivery["destination"],
            "coordinates": _json.loads(delivery["target"]),
            "path": delivery["path"],
            "reference": delivery["reference"],
            "content_revision": delivery["content_revision"],
            "created_at": delivery["created_at"],
        }
    )
    return result


@tool(role="reader")
def list_documentation_models() -> dict[str, object]:
    """List configured documentation providers and safe availability reasons."""
    from .. import model_settings
    from ..docgen.config import model_choices

    selected = model_settings.get("docgen")
    return {
        "default_provider": "agent" if selected.external_agent else selected.provider,
        "models": model_choices(selected),
        "agent_review": selected.agent_review,
    }


@tool(role="reader")
def list_documentation_runs() -> dict[str, object]:
    """The newest 100 documentation runs, without draft bodies."""
    return run_history()


def run_history(
    page: int | None = None, q: str = "", status: RunFilter = "all"
) -> dict[str, object]:
    """List documentation runs, newest first, each with a derived `status`
    (queued/running/document_written/document_superseded/nothing_written/failed).
    A run whose page was replaced reports `document_superseded`, while its
    stored `outcome` remains `document_written`; the matching
    `document_superseded` boolean stays as explanatory detail.

    Each row carries `draft_chars` rather than the draft itself; fetch one run
    with get_documentation_run to read the text a refused run wrote.

    Filter by prompt, ID, title or profile with q and by status. Set page
    (starting at 1) to receive 50 runs with total and size. Without a page,
    returns the most recent 100 matching runs."""
    from .. import docs_store

    if page is not None and not 1 <= page <= 1_000_000_000:
        raise ValueError("Invalid history page")
    size = 100 if page is None else 50
    rows, total = docs_store.run_page(
        drafts_db(), size, ((page or 1) - 1) * size, q, status
    )
    runs = [docs_store.serialize_run(row) for row in rows]
    if page is None:
        return {"runs": runs}
    return {"runs": runs, "total": total, "size": size}


@tool(role="writer", real_role=True)
def cancel_documentation_run(run_id: str) -> dict[str, object]:
    """Cancel a waiting external writing or review request without automatic retries.
    Only the requester or an admin may cancel. Active leases and saved documents
    are protected. Pass the run ID, not the agent task ID."""
    from .. import auth, docs_store

    principal = auth.current_principal.get()
    conn = drafts_db()
    docs_store.cancel_run(
        conn,
        run_id,
        actor_id=principal.id if principal else None,
        is_admin=principal is None or principal.is_admin,
    )
    return docs_store.serialize_run(
        require(docs_store.get_run(conn, run_id), "cancelled run")
    )


@tool(role="reader")
def get_documentation_run(run_id: str) -> dict[str, Any]:
    """Fetch one documentation run by id, including outcome, document_id,
    error, derived `status`, and `document_superseded`. A run whose page was
    replaced reports status `document_superseded`, not `document_written`,
    while its stored outcome remains `document_written`; the boolean stays as
    explanatory detail.

    A run the review gate turned down carries the draft it refused, as
    `draft_title` and `draft_body`, so the findings can be read against the
    text they quote. Both are null when no document was written.
    `draft_concept_links` and `draft_flows` are what that draft's body links
    and places, shaped as a document's `concept_links` and `flows`.

    `retryable` says whether the run can be started again as it was.

    Returns the serialized run row. Raises for an unknown run_id."""
    from .. import docs_store

    row = docs_store.get_run(drafts_db(), run_id)
    if row is None:
        raise ValueError(f"documentation run not found: {run_id}")
    replacement = docs_store.prior_run(drafts_db(), retry_of=run_id)
    return {
        **docs_store.serialize_run_detail(row),
        "replacement_id": replacement,
        "retryable": replacement is None and _retry_refusal(row) is None,
    }


@tool(role="reader")
def list_generated_documents() -> dict[str, object]:
    """List generated documents, newest first, omitting each document body.

    Each carries `stale`: {status, changes}. `status` is "out_of_date" once a
    statement the current revision cites was edited, deleted or merged away
    since it was reviewed, or relabelled so the document's audience may no
    longer see it; "current" otherwise, and "unknown" for a revision saved
    before citations were recorded. Each change gives `statement_id`, `change`
    (edited/deleted/merged/no_longer_visible), `old_text`, `new_text` and
    `merged_into`; revise_document(update_sources=True) addresses them.
    A document is also out of date once the steps of a flow it places
    changed: `stale.flow_changes` gives, per changed link, `flow`, `title`,
    `change` (step_added/step_removed/condition_changed), `link_type`,
    `source_text` and `target_text`.

    Returns {"documents": [document summaries]}; get_generated_document returns
    the body."""
    return document_library(None)


def document_library(requested_locales: list[str] | None) -> dict[str, object]:
    from .. import docs_store

    rows = docs_store.list_documents(drafts_db(), limit=None)
    stale = _freshness([str(row["id"]) for row in rows])
    requested = set(map(locales.normalize, requested_locales or []))
    missing: dict[str, set[str]] = {}
    for row in rows:
        if row["group_id"] not in missing:
            missing[row["group_id"]] = requested.copy()
        missing[row["group_id"]].discard(row["locale"])
    return {
        "documents": [
            {
                **docs_store.serialize_document_summary(row),
                "missing_locales": sorted(missing[row["group_id"]]),
                "stale": stale[row["id"]],
            }
            for row in rows
        ]
    }


@tool(role="reader")
def get_generated_document(document_id: str) -> dict[str, Any]:
    """Fetch one generated document by id, including its body.

    group_id is shared by all locales. For a translation, source_document_id
    and source_revision identify its exact basis. translation_outdated means
    that source now has a different source_current_revision. Use
    get_document_history for the source text and revision diffs.

    `publication` is null or the reported live URL, revision and its audience.
    Compare with `current_revision` for newer edits. Use `publication_version`
    when recording a deployment. `published_revision` tracks GitHub delivery only.
    Share links only with the deployed revision's audience.

    A document with a pull request first asks GitHub what became of it, at
    most once a minute; `pull_request.refreshed_at` says when the state shown
    was read. `stale` is as in list_generated_documents. Returns the
    serialized document row, with the `concept_links` its body's `[[Name]]`
    links matched and the `flows` it places, each with its drawing. Raises
    for an unknown document_id."""
    from .. import docs_store
    from ..docgen import publication

    publication.refresh_pull_request(drafts_db(), document_id)
    row = docs_store.get_document(drafts_db(), document_id)
    if row is None:
        raise ValueError(f"generated document not found: {document_id}")
    revision = docs_store.get_revision(
        drafts_db(), document_id, int(row["current_revision"])
    )
    return {
        **docs_store.serialize_document(row),
        **({} if revision is None else docs_store.links_and_flows(revision)),
        "stale": _freshness([document_id])[document_id],
    }


def _freshness(document_ids: list[str]) -> dict[str, dict[str, object]]:
    from .. import document_freshness

    return {
        document_id: freshness.as_dict()
        for document_id, freshness in document_freshness.for_documents(
            drafts_db(), db, document_ids
        ).items()
    }


@tool(role="writer", real_role=True)
def request_documentation_plan(guideline_set: str) -> PlanSummary:
    """Plan which documents a writing profile's audience needs, as Documents
    → Plan does: one planning call proposes documents to create and updates
    of existing ones, placing statements no document of the profile cites.
    It runs on the server's model or, while documentation planning is set to
    External agent, as a `documentation_planning` task an agent claims.
    Nothing is written until an item is approved, by a person or by the
    profile's AI plan reviewer.

    Returns the new plan: its `activity` while it runs, `outcome` once
    finished and `agent_task` when an agent makes it. Raises when the profile
    does not exist, has no template or audience, or a plan for it is already
    being made."""
    from .. import auth as _auth
    from .. import documentation_planning

    principal = _auth.current_principal.get()
    plan_id = documentation_planning.start(
        guideline_set,
        created_by=principal.id if principal is not None else _auth.LOCAL_ADMIN_ID,
    )
    return documentation_plan_view.plan_summary(plan_id)


@tool(role="reader")
def get_documentation_plan(guideline_set: str) -> PlanView:
    """Read a writing profile's documentation plan, as Documents → Plan
    shows it: the latest plan (`latest`, with `outcome`, `error` and the
    `agent_task` an agent makes it through), its `items` with their state,
    the AI reviewer's decision and reason (`review`), the run each approved
    item started and why one could not start (`start_error`), the open
    `review_task`, out-of-date documents (`stale`), concepts without a
    document (`coverage`), the statements no document of the profile cites
    (`uncovered`, `uncovered_statements`) and those dismissed for it
    (`dismissed_uncovered`), and the profile's `planning`, `plan_review` and
    `recovery` policies with `recovery_note` when automatic planning failed.
    The statements are those the profile's audience may see."""
    return documentation_plan_view.view(guideline_set)


@tool(role="writer", real_role=True)
def record_document_publication(
    document_id: str,
    url: str | None,
    revision: StrictInt | None,
    expected_publication_version: StrictInt,
) -> dict[str, object]:
    """Record a confirmed external deployment. This never deploys or visits a URL.

    Use the exact deployed revision (including a rollback) and its HTTP(S)
    URL without credentials. A review, PR or merge alone is never confirmation.
    Pass null for both url and revision only after a confirmed withdrawal.
    Supply publication_version from list_documentation or get_generated_document
    as expected_publication_version. Retry with identical arguments. On conflict
    recheck the deployment before replacing another report. Writers and admins only.
    """
    from .. import docs_store

    return docs_store.record_publication(
        drafts_db(), document_id, url, revision, expected_publication_version
    )


@tool(role="writer", real_role=True)
def set_website_page(
    document_id: str,
    path: str | None,
    description: str | None,
    position: StrictInt | None = None,
    expected_version: StrictInt = 0,
) -> dict[str, object]:
    """Put a document on its profile's website, or move or remove it.

    `path` is the page address without a leading slash or language, such as
    `account/sign-in`; the first parts choose the menu section, so reuse those
    of neighbouring documents. `description` is one line for search results,
    in the document's language. `position` orders pages within a section.
    Translations share path and position: changing them moves every language.
    Pass null for path and description to take only this document off the site.

    Read `website_page` and `website_page_version` from get_generated_document
    or list_documentation and pass the version as `expected_version`. Nothing
    is published: the change appears in the next website build that an
    administrator reviews and confirms. Writers and admins only."""
    from .. import website_pages

    return website_pages.set_page(
        drafts_db(), document_id, path, description, position, expected_version
    )


@tool(role="writer", real_role=True)
def deliver_document(
    document_id: str,
    destination: str,
    expected_revision: int,
) -> dict[str, object]:
    """Publish a selected internal version through its GitHub review flow:
    open or update the document's pull request. Merging it stays with the
    destination repository.

    Only for a document whose writing profile lets agents deliver (its
    delivery setting is `agents` or `auto`); otherwise people deliver it
    from the web app. Existing documents reuse recorded repository coordinates and path. A
    receipt belongs to the captured immutable version even when generation
    advances the document while GitHub is processing the publication. The
    pull request is tracked: get_generated_document reports whether it is
    open, merged or closed. Returns {destination, path, reference,
    content_revision, pull_request_number, revision}.
    """
    from .. import auth, docs_store, documentation_profiles
    from ..docgen import publication

    if expected_revision < 1:
        raise ValueError("expected_revision must be a revision number from 1")
    row = docs_store.get_document(drafts_db(), document_id)
    if row is None:
        raise ValueError("generated document not found")
    profile = next(
        (
            item
            for item in documentation_profiles.capture(prompts_db()).profiles
            if item.name == row["guideline_set"]
        ),
        None,
    )
    if profile is None or profile.delivery == "people":
        raise auth.RoleRequired(
            f"Writing profile '{row['guideline_set']}' does not let agents deliver "
            "its documents. A person can deliver it from the web app, or turn on "
            "Agents may deliver for the profile in Settings → Documentation."
        )
    return publication.publish(drafts_db(), document_id, destination, expected_revision)


@tool(role="reader")
def list_documentation_destinations() -> dict[str, Any]:
    """List configured documentation destinations by generic identity.

    Returns no credential and no credential environment variable name.
    """
    from ..docgen import destinations

    try:
        configured = destinations.load_destinations()
    except destinations.DestinationError as exc:
        raise ValueError(str(exc)) from None
    return {
        "destinations": [
            {
                "name": destination.name,
                "type": "github",
                "path_template": destination.path_template,
                "coordinates": destination.coordinates(),
            }
            for destination in configured.values()
        ]
    }
