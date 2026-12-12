"""A writing profile's documentation plan as the plan page and the MCP tools
read it: the latest plan and its items with their runs and reviews, the
out-of-date documents, the coverage gaps and the uncovered statements.

Everything is computed when the plan is read, from what
`documentation_planning` and `doc_plans` keep.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Literal

from pydantic import BaseModel

from . import (
    agent_tasks,
    audience_scope,
    doc_plans,
    docs_store,
    documentation_profiles,
    drafts_store,
    product_settings,
    store,
)
from .documentation_planning import (
    KEY_KINDS,
    STATEMENT_CHARS,
    GivenUp,
    Target,
    Unavailable,
    clip,
    declined_revision,
    dismissed_statements,
    given_up,
    maintenance_items,
    profile_documents,
    recovery_retries,
    stale_key,
    target,
    uncovered,
)

_COVERAGE_ROWS = 25
_UNCOVERED_ROWS = 50


class RunState(BaseModel):
    id: str
    status: str
    queue_position: int | None = None
    document_id: str | None
    #: The refusing review left findings a retry can brief the writer with.
    review_notes: bool = False


class ItemReview(BaseModel):
    #: None when the review failed and the item waits for a person.
    decision: Literal["approve", "dismiss"] | None
    reason: str
    #: The agent that reviewed it; None for the server's model.
    reviewer: str | None
    at: str
    #: How often a review of the item failed.
    failures: int = 0


class PlanItem(BaseModel):
    id: str
    action: doc_plans.Action
    title: str
    document_type: str
    anchor_entity_id: str | None
    anchor_name: str | None
    document_id: str | None
    rationale: str
    priority: doc_plans.Priority
    statement_ids: list[str]
    state: str
    run: RunState | None
    #: Proposed by the maintenance worker because cited statements changed,
    #: rather than by the planner.
    maintenance: bool = False
    #: The AI reviewer's decision, when the profile's items are reviewed.
    review: ItemReview | None = None
    #: Why the sweep could not start the item's run, the last time it tried.
    start_error: str | None = None
    #: Why automatic recovery ended for this item.
    given_up: str | None = None


class StatementChange(BaseModel):
    statement_id: str
    change: str
    old_text: str
    new_text: str | None
    merged_into: str | None


class StaleItem(BaseModel):
    document_id: str
    title: str
    document_type: str
    revision: int
    changes: list[StatementChange]


class CoverageGap(BaseModel):
    entity_id: str
    name: str
    statements: int


class UncoveredStatement(BaseModel):
    id: str
    kind: str
    text: str


class PlanSummary(BaseModel):
    id: str
    created_at: str
    finished_at: str | None
    outcome: str | None
    error: str | None
    activity: str | None
    provider: str | None
    model: str | None
    #: Every token the plan's model call used; None when an agent made it.
    tokens: int | None
    proposed: int | None
    dropped: dict[str, int]
    #: The task an outside agent makes the plan through, when one does.
    agent_task: agent_tasks.View | None = None


class AudienceRef(BaseModel):
    id: str
    name: str
    scope: str


class PlanView(BaseModel):
    guideline_set: str
    audience: AudienceRef | None
    unavailable: str | None
    latest: PlanSummary | None
    items: list[PlanItem]
    stale: list[StaleItem]
    coverage: list[CoverageGap]
    #: Visible statements no document of the profile cites, apart from those
    #: dismissed for it; `uncovered` lists the first of them.
    uncovered_statements: int
    uncovered: list[UncoveredStatement]
    dismissed_statements: int
    #: The first statements dismissed for the profile the audience may still
    #: see, which can be restored.
    dismissed_uncovered: list[UncoveredStatement] = []
    planning: documentation_profiles.Planning
    plan_review: documentation_profiles.PlanReview
    recovery: documentation_profiles.Recovery = "person"
    #: What automatic planning does after its last plan failed.
    recovery_note: str | None = None
    #: The open task an outside agent reviews the items through, when one is.
    review_task: agent_tasks.View | None = None
    visible_statements: int
    new_since_plan: int | None
    replan_hint: bool
    dismissed: int
    approve_batch: int


def _summary(row: sqlite3.Row, drafts: sqlite3.Connection) -> PlanSummary:
    summary = json.loads(row["summary"]) if row["summary"] else {}
    tokens = summary.get("tokens")
    proposed = summary.get("proposed")
    return PlanSummary(
        id=str(row["id"]),
        created_at=str(row["created_at"]),
        finished_at=row["finished_at"],
        outcome=row["outcome"],
        error=row["error"],
        activity=row["activity"],
        provider=row["provider"],
        model=row["model"],
        tokens=sum(int(count) for count in tokens.values())
        if isinstance(tokens, dict)
        else None,
        proposed=int(proposed) if proposed is not None else None,
        dropped={str(k): int(v) for k, v in summary.get("dropped", {}).items()},
        agent_task=None
        if (task := agent_tasks.latest_for(drafts, str(row["id"]))) is None
        else agent_tasks.view(task),
    )


def plan_summary(plan_id: str) -> PlanSummary:
    drafts = drafts_store.connection()
    row = doc_plans.get_plan(drafts, plan_id)
    if row is None:
        raise LookupError(f"documentation plan not found: {plan_id}")
    return _summary(row, drafts)


def _coverage_and_recency(
    conn: sqlite3.Connection, scope: audience_scope.Scope, since: str | None
) -> tuple[dict[str, tuple[str, int]], int | None]:
    """Per concept its name and visible statement count, and how many visible
    statements were written after `since` or, for an external audience,
    labelled or had a grant confirmed after it, read in the scope. An internal
    audience already sees unlabelled statements, so a label never makes one
    newly visible to it."""
    labelled = scope.audience.scope == "external"
    sees = sorted(scope.audience.sees)
    with audience_scope.applied(conn, scope):
        counts = {
            str(row["entity_id"]): (str(row["name"]), int(row["statements"]))
            for row in conn.execute(
                "SELECT n.entity_id, COUNT(DISTINCT m.statement_id) AS statements, "
                "COALESCE((SELECT text FROM names WHERE id = e.preferred_name_id), "
                "MIN(n.text)) AS name "
                "FROM statement_mentions m JOIN names n ON n.id = m.name_id "
                "JOIN entities e ON e.id = n.entity_id GROUP BY n.entity_id"
            )
        }
        recent = (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM statements s "
                    "LEFT JOIN main.statement_audience_labels l ON l.statement_id = s.id "
                    "WHERE s.created_at > ? OR (? AND (l.labelled_at > ? "
                    "OR EXISTS (SELECT 1 FROM json_each(l.decisions) d "
                    "WHERE d.key IN (SELECT value FROM json_each(?)) "
                    "AND json_extract(d.value, '$.at') > ?)))",
                    (since, labelled, since, json.dumps(sees), since),
                ).fetchone()[0]
            )
            if since is not None
            else None
        )
    return counts, recent


def _uncovered_rows(
    conn: sqlite3.Connection, ids: frozenset[str]
) -> list[UncoveredStatement]:
    """The first uncovered statements, as the planner ranks them: key kinds,
    then the most connected."""
    return [
        UncoveredStatement(
            id=str(row["id"]),
            kind=str(row["kind"]),
            text=clip(str(row["text"]), STATEMENT_CHARS) or "",
        )
        for row in conn.execute(
            "SELECT s.id, s.kind, s.text FROM statements s "
            "WHERE s.id IN (SELECT value FROM json_each(?)) "
            "ORDER BY s.kind NOT IN (SELECT value FROM json_each(?)), "
            "(SELECT COUNT(*) FROM statement_links l WHERE l.from_statement_id = s.id "
            "OR l.to_statement_id = s.id) DESC, s.id LIMIT ?",
            (json.dumps(sorted(ids)), json.dumps(KEY_KINDS), _UNCOVERED_ROWS),
        )
    ]


def view(guideline_set: str) -> PlanView:
    from .server import runtime

    drafts = drafts_store.connection()
    limits = product_settings.get(product_settings.DocumentationPlanningSettings)
    latest = doc_plans.latest_plan(drafts, guideline_set)
    planned_row = doc_plans.latest_planned(drafts, guideline_set)
    snapshot = documentation_profiles.capture()
    try:
        planned: Target | None = target(guideline_set, snapshot)
        unavailable = None
    except Unavailable as exc:
        planned, unavailable = None, str(exc)
    documents = profile_documents(drafts, runtime.db, guideline_set)
    dismissed = {str(row["key"]) for row in doc_plans.dismissed(drafts, guideline_set)}
    statements_dismissed = dismissed_statements(dismissed)
    counts: dict[str, tuple[str, int]] = {}
    recent: int | None = None
    visible = 0
    open_statements: frozenset[str] = frozenset()
    rows: list[UncoveredStatement] = []
    restorable: list[UncoveredStatement] = []
    if planned is not None:
        substrate = store.substrate_connection()
        scope = audience_scope.capture(substrate, planned.audience)
        visible = len(scope.statement_ids)
        counts, recent = _coverage_and_recency(
            substrate, scope, planned_row["created_at"] if planned_row else None
        )
        open_statements = uncovered(
            scope.statement_ids,
            (sid for document in documents for sid in document.cited),
            statements_dismissed,
        )
        rows = _uncovered_rows(substrate, open_statements)
        restorable = _uncovered_rows(
            substrate, frozenset(statements_dismissed & scope.statement_ids)
        )
    anchored = {document.anchor_entity_id for document in documents}
    items = doc_plans.items(drafts, str(planned_row["id"])) if planned_row else []
    maintained = maintenance_items(drafts, guideline_set, documents)
    maintained_keys = {str(row["key"]) for row in maintained}
    all_plans = doc_plans.plans(drafts, guideline_set)
    abandoned = given_up(drafts, guideline_set, snapshot)
    shown_ids = {str(row["id"]) for row in [*items, *maintained]}
    earlier_abandoned = [
        row
        for plan in all_plans
        if plan["kind"] == "model"
        for row in doc_plans.items(drafts, str(plan["id"]))
        if str(row["id"]) in abandoned
        and str(row["id"]) not in shown_ids
        and _automation_gave_up(drafts, row)
    ]
    reviewed = {
        item_id: review
        for shown in all_plans
        for item_id, review in doc_plans.reviews(shown).items()
    }
    failures = {
        item_id: failure.error
        for shown in all_plans
        for item_id, failure in doc_plans.start_failures(shown).items()
    }
    profile = next((p for p in snapshot.profiles if p.name == guideline_set), None)
    return PlanView(
        guideline_set=guideline_set,
        audience=AudienceRef(
            id=planned.audience.id,
            name=planned.audience.name,
            scope=planned.audience.scope,
        )
        if planned is not None
        else None,
        unavailable=unavailable,
        latest=_summary(latest, drafts) if latest is not None else None,
        items=[
            _item(
                drafts,
                row,
                counts,
                reviewed,
                failures,
                abandoned,
                maintenance=maintenance,
            )
            for maintenance, rows in (
                (False, items),
                (True, maintained),
                (False, earlier_abandoned),
            )
            for row in rows
        ],
        stale=[
            StaleItem(
                document_id=document.id,
                title=document.title,
                document_type=document.document_type,
                revision=document.revision,
                changes=[
                    StatementChange(**asdict(change))
                    for change in document.freshness.changes
                ],
            )
            for document in documents
            if document.freshness.status == "out_of_date"
            and not declined_revision(document, dismissed)
            and stale_key(document) not in maintained_keys
        ],
        coverage=[
            CoverageGap(entity_id=entity, name=name, statements=count)
            for entity, (name, count) in sorted(
                counts.items(), key=lambda item: (-item[1][1], item[1][0].lower())
            )
            if count >= limits.coverage_min_statements and entity not in anchored
        ][:_COVERAGE_ROWS],
        uncovered_statements=len(open_statements),
        uncovered=rows,
        dismissed_statements=len(statements_dismissed),
        dismissed_uncovered=restorable,
        planning=profile.planning if profile is not None else "off",
        plan_review=profile.plan_review if profile is not None else "person",
        recovery=profile.recovery if profile is not None else "person",
        recovery_note=_recovery_note(drafts, latest, guideline_set, snapshot),
        review_task=next(
            (
                agent_tasks.view(task)
                for task in agent_tasks.open_tasks(drafts, "plan_review")
                if task.state.get("guideline_set") == guideline_set
            ),
            None,
        ),
        visible_statements=visible,
        new_since_plan=recent,
        replan_hint=recent is not None and recent >= limits.replan_hint_statements,
        dismissed=len(dismissed) - len(statements_dismissed),
        approve_batch=limits.approve_batch,
    )


def _recovery_note(
    drafts: sqlite3.Connection,
    latest: sqlite3.Row | None,
    guideline_set: str,
    snapshot: documentation_profiles.CatalogueSnapshot,
) -> str | None:
    if latest is None or not latest["automatic"] or latest["outcome"] != "failed":
        return None
    failed = doc_plans.failed_in_a_row(drafts, guideline_set)
    retries = recovery_retries(guideline_set, "plan", snapshot)
    if not retries:
        return "Automatic planning waits until someone plans again."
    if failed > retries:
        return (
            f"Automatic planning gave up after {failed} failed plans; it plans "
            "by itself again once someone plans."
        )
    return f"Automatic planning tries again (retry {failed} of {retries})."


def _automation_gave_up(drafts: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """An earlier plan's item stays on the plan page when automatic work on
    it ended: it was never started, or its run's retries were given up.
    Runs that simply failed under a person's recovery stay in the history."""
    if row["state"] == "proposed":
        return True
    run = docs_store.get_run(drafts, str(row["run_id"] or ""))
    return run is not None and run["recovery"] == "gave_up"


def _item(
    drafts: sqlite3.Connection,
    row: sqlite3.Row,
    counts: dict[str, tuple[str, int]],
    reviewed: dict[str, doc_plans.Review],
    failures: dict[str, str],
    abandoned: dict[str, GivenUp],
    *,
    maintenance: bool,
) -> PlanItem:
    run = docs_store.get_run(drafts, str(row["run_id"])) if row["run_id"] else None
    anchor = row["anchor_entity_id"]
    return PlanItem(
        id=str(row["id"]),
        action=row["action"],
        title=str(row["title"]),
        document_type=str(row["document_type"]),
        anchor_entity_id=anchor,
        anchor_name=counts[anchor][0] if anchor in counts else None,
        document_id=row["document_id"],
        rationale=str(row["rationale"]),
        priority=row["priority"],
        statement_ids=json.loads(row["statement_ids"]),
        state=str(row["state"]),
        maintenance=maintenance,
        review=ItemReview(**asdict(review))
        if (review := reviewed.get(str(row["id"]))) is not None
        else None,
        run=RunState(
            id=str(run["id"]),
            status=docs_store.status_for(run),
            queue_position=run["queue_position"],
            document_id=run["document_id"],
            review_notes=bool(
                run["summary"] and json.loads(run["summary"]).get("review_findings")
            ),
        )
        if run is not None
        else None,
        start_error=failures.get(str(row["id"]))
        if row["state"] == "proposed"
        else None,
        given_up=abandoned[str(row["id"])].reason
        if str(row["id"]) in abandoned
        else None,
    )
