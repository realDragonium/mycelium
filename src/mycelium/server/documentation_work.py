"""The documentation workspace over every transport: its lists, a document's
history, retries and the decisions on a writing profile's plan.

Reads are open to any caller; anything that writes or starts a run needs a real
writer, as in the web app, whose documentation routes call these same
functions.
"""

from __future__ import annotations

import difflib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from .. import (
    auth,
    document_maintenance,
    documentation_planning,
    documentation_profiles,
    locales,
    product_settings,
)
from ..docgen import site
from ..docs_store import RunFilter
from ..runtime import caller, db, drafts_db
from .documentation import (
    document_library,
    get_document_revision,
    list_document_revisions,
    list_documentation_destinations,
    list_documentation_models,
    retry_documentation_run,
    run_history,
)
from .registry import tool


def _profile_audiences(
    snapshot: documentation_profiles.CatalogueSnapshot,
) -> dict[str, dict[str, str] | None]:
    """Which audience each profile writes for, so the generate form can say."""
    return {
        profile.name: (
            {"id": audience.id, "name": audience.name, "scope": audience.scope}
            if (audience := snapshot.audience(profile.name)) is not None
            else None
        )
        for profile in snapshot.profiles
    }


def documentation_options(principal: auth.Principal) -> dict[str, object]:
    snapshot = documentation_profiles.capture()

    return {
        **list_documentation_models(),
        "can_generate": auth.principal_has_real_role(principal, "writer"),
        "guideline_sets": snapshot.catalogue(),
        "profile_audiences": _profile_audiences(snapshot),
        "profile_locales": {
            profile.name: profile.locale for profile in snapshot.profiles
        },
        "max_prompt_chars": product_settings.get(
            product_settings.DocgenSettings
        ).max_prompt_chars,
    }


DocumentationList = Literal[
    "documents", "runs", "destinations", "options", "maintenance"
]


@tool(role="reader")
def list_documentation(
    kind: DocumentationList = "documents",
    page: int | None = None,
    q: str = "",
    status: RunFilter = "all",
    requested_locales: list[locales.Locale] | None = None,
) -> dict[str, object]:
    """List what the Documents workspace shows.

    `documents`: every generated document with its profile, type, concept,
    locale, group_id, current_revision, publication_version and whether it is out of date. Pass
    requested_locales (e.g. ["en-GB", "nl-NL"]) for missing_locales per group.
    translation_outdated compares source_revision with source_current_revision.
    `publication` is null or the reported live URL, revision and its audience.
    Share only with that audience. `published_revision` is GitHub delivery only.
    `runs`: recent documentation
    runs with their status. For runs, use q for a prompt, profile, title
    or ID and status to narrow results. Set page (starting at 1) to get
    50 runs with a total instead of only the latest 100. `destinations`: the configured places documents
    are delivered to. `options`: the models a run may use, the writing
    profiles with their document types and the audience each writes for,
    the longest request allowed and whether the caller may start runs.
    `maintenance`: documents kept current by their profile's maintenance
    policy, with what is waiting or failed."""
    if kind == "documents":
        return document_library(requested_locales)
    if kind == "runs":
        return run_history(page, q, status)
    if kind == "destinations":
        return list_documentation_destinations()
    if kind == "options":
        return documentation_options(caller())
    return document_maintenance.feed(drafts_db()).model_dump(mode="json")


_DIFF_OPS: dict[str, Literal["+", "-", " "]] = {"+": "+", "-": "-", " ": " "}


class DiffLine(BaseModel):
    #: "+" added, "-" removed, " " unchanged context, "@" a hunk header.
    op: Literal["+", "-", " ", "@"]
    text: str


class RevisionDiff(BaseModel):
    document_id: str
    from_revision: int
    to_revision: int
    lines: list[DiffLine]


def revision_diff(document_id: str, revision: int) -> RevisionDiff:
    """A revision's body against the one it was revised from."""
    from .. import docs_store

    conn = drafts_db()
    new = docs_store.get_revision(conn, document_id, revision)
    if new is None:
        raise LookupError("revision not found")
    previous_revision = int(new["parent_revision"] or revision - 1)
    old = docs_store.get_revision(conn, document_id, previous_revision)
    if old is None:
        raise LookupError("no earlier revision to compare")
    diff = list(
        difflib.unified_diff(
            str(old["body"]).splitlines(),
            str(new["body"]).splitlines(),
            lineterm="",
            n=2,
        )
    )[2:]  # the ---/+++ file headers
    lines = [
        DiffLine(op="@", text=line)
        if line.startswith("@@")
        else DiffLine(op=_DIFF_OPS[line[0]], text=line[1:])
        for line in diff
    ]
    return RevisionDiff(
        document_id=document_id,
        from_revision=previous_revision,
        to_revision=revision,
        lines=lines,
    )


@tool(role="reader")
def get_document_history(
    document_id: str, revision: int | None = None, diff: bool = False
) -> dict[str, object]:
    """Read a generated document's history, as its History tab shows it.

    Without `revision`: every revision with who or what made it and why.
    With `revision`: that revision's title and body; with `diff` as well,
    its body against the revision it was revised from, line by line."""
    if revision is None:
        return list_document_revisions(document_id)
    if diff:
        return revision_diff(document_id, revision).model_dump(mode="json")
    return get_document_revision(document_id, revision)


@tool(role="writer", real_role=True)
def retry_documentation(
    run_id: str | None = None,
    item_id: str | None = None,
    with_review_notes: bool = False,
) -> dict[str, object]:
    """Start a documentation run that wrote nothing again, as Retry does in
    the web app: the run `run_id` with the same request, profile, type and
    concept, or the run of the plan item `item_id`. Give exactly one.
    `with_review_notes` briefs the writer with the findings of the review
    that refused it. A person's retry starts the profile's recovery count
    again. Real writers and admins only. Returns the new run."""
    if (run_id is None) == (item_id is None):
        raise ValueError("Give exactly one of run_id or item_id.")
    if run_id is not None:
        return retry_documentation_run(run_id, with_review_notes=with_review_notes)
    assert item_id is not None
    return documentation_planning.retry(item_id, with_review_notes=with_review_notes)


class ApprovedItem(BaseModel):
    item_id: str
    run: dict[str, object] | None = None
    error: str | None = None


def approve_items(item_ids: list[str], decided_by: str) -> list[ApprovedItem]:
    """Approve several items; each starts its own run, and one that cannot
    start reports why without stopping the rest."""
    limit = product_settings.get(
        product_settings.DocumentationPlanningSettings
    ).approve_batch
    if len(item_ids) > limit:
        raise ValueError(f"Approve at most {limit} items at a time.")
    results: list[ApprovedItem] = []
    for item_id in dict.fromkeys(item_ids):
        try:
            run = documentation_planning.approve(item_id, decided_by=decided_by)
        except (ValueError, LookupError) as exc:
            results.append(ApprovedItem(item_id=item_id, error=str(exc)))
        else:
            results.append(ApprovedItem(item_id=item_id, run=run))
    return results


class ApproveItems(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve"]
    item_ids: list[str] = Field(min_length=1)


class DismissItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["dismiss_item"]
    item_id: str


class UncoveredStatement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["dismiss_uncovered", "restore_uncovered"]
    guideline_set: str
    statement_id: str


class DismissStale(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["dismiss_stale"]
    guideline_set: str
    document_id: str
    #: The out-of-date revision being dismissed.
    revision: int = Field(ge=1, strict=True)


PlanDecision = Annotated[
    ApproveItems | DismissItem | UncoveredStatement | DismissStale,
    Field(discriminator="action"),
]
#: The HTTP mirror and in-process callers pass `request` as a dict.
_plan_decision: TypeAdapter[PlanDecision] = TypeAdapter(PlanDecision)


class PlanDecided(BaseModel):
    #: Per approved item: the run it started, or why it could not start.
    approved: list[ApprovedItem] | None = None
    done: bool = True


@tool(role="writer", real_role=True)
def decide_documentation_plan(request: PlanDecision) -> dict[str, JsonValue]:
    """Decide on a writing profile's documentation plan as a person does in
    Documents → Plan, recorded as the caller's. Real writers and admins
    only.

    `approve` approves plan items (`item_ids`), each starting its run;
    `dismiss_item` dismisses one; `dismiss_uncovered` and
    `restore_uncovered` take a statement (`guideline_set`, `statement_id`)
    out of or back into what the profile's documents should cover;
    `dismiss_stale` says an out-of-date document (`guideline_set`,
    `document_id`, `revision`) needs no update. Read the plan with
    `get_documentation_plan` first; retry an item with
    `retry_documentation`."""
    request = _plan_decision.validate_python(request)
    return _decide(request).model_dump(mode="json", exclude_none=True)


def _decide(request: PlanDecision) -> PlanDecided:
    decided_by = caller().id
    if isinstance(request, ApproveItems):
        return PlanDecided(approved=approve_items(request.item_ids, decided_by))
    if isinstance(request, DismissItem):
        documentation_planning.dismiss_item(request.item_id, decided_by=decided_by)
    elif isinstance(request, DismissStale):
        documentation_planning.dismiss_stale(
            request.guideline_set,
            request.document_id,
            request.revision,
            decided_by=decided_by,
        )
    elif request.action == "dismiss_uncovered":
        documentation_planning.dismiss_statement(
            request.guideline_set, request.statement_id, decided_by=decided_by
        )
    else:
        documentation_planning.restore_statement(
            request.guideline_set, request.statement_id
        )
    return PlanDecided()


def site_archive(
    guideline_set: str, *, title: str | None, feedback_url: str | None
) -> bytes:
    """A writing profile's current documents as a zipped static site, read
    through the audience the profile writes for (`docgen.site`). Raises
    `site.SiteRefused` when the profile or an address in it cannot be used."""
    files, _ = site.build_site(
        db(),
        drafts_db(),
        profile=guideline_set,
        audience=site.profile_audience(guideline_set),
        feedback_url=feedback_url,
        title=title,
    )
    return site.archive(files)
