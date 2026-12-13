"""Durable internal review attempts, separate from authoritative draft reviews."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Sequence, Set
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from typing_extensions import TypedDict

from . import ai_prompts, timestamps
from .ai.types import ReasoningEffort
from .drafts_store import MAX_EVIDENCE, Evidence


class Precondition(TypedDict):
    kind: Literal["entity", "statement"]
    id: str
    fingerprint: str


Mode = Literal["off", "review-only", "auto-apply"]
AutoApply = Literal["clean", "with_corrections"]
Label = Literal["good", "changes_suggested", "reject", "needs_context"]
Application = Literal["unapplied", "applied", "rejected", "needs_human", "held"]


class LinkRef(BaseModel):
    """One link, named by both ends. In an upsert_statements batch the
    batch's own statements are "@N"."""

    model_config = ConfigDict(extra="forbid", strict=True)
    from_id: str = Field(min_length=1, max_length=200)
    link_type: str = Field(min_length=1, max_length=200)
    to_id: str = Field(min_length=1, max_length=200)
    when_json: str | None = Field(
        description="The link's `when` tree as a JSON object, or null for none. "
        "drop_link needs it only to choose between links that differ by condition."
    )


class Correction(BaseModel):
    """One precise change to a queued draft. Indices and @ references name
    the draft as submitted; everything a correction does not name stays."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "edit", "add_link", "drop_link", "drop_statement", "strike", "append"
    ]
    operation_ref: str | None = Field(
        description="The queued operation changed; null only for append."
    )
    statement: int | None = Field(
        description="The 0-based index of the statement in an upsert_statements "
        "batch, for edit and drop_statement; null otherwise."
    )
    text: str | None = Field(description="edit: the statement's new text.")
    kind: str | None = Field(description="edit: the statement's new kind.")
    description: str | None = Field(
        description="edit of an upsert_entity: the entity's new description."
    )
    link: LinkRef | None = Field(description="add_link and drop_link: the link.")
    tool_name: str | None = Field(description="append: the tool to call.")
    payload_json: str | None = Field(
        description="append: the tool's arguments as one JSON object."
    )
    reason: str = Field(min_length=1, max_length=2000)


class LegacyCorrection(BaseModel):
    """A correction recorded before precise corrections, kept readable."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["revise", "strike", "append"]
    operation_ref: str | None
    tool_name: str | None
    payload_json: str | None
    reason: str


class Contradiction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    statement_id: str = Field(min_length=1, max_length=200)
    resolution: str = Field(min_length=1, max_length=2000)


class AliasDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    operation_ref: str
    decision: Literal["accept", "reject"]
    quote: str = Field(min_length=1, max_length=4000)
    reason: str = Field(min_length=1, max_length=2000)


MAX_CORRECTIONS = 12


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: Label
    rationale: str = Field(min_length=1, max_length=6000)
    questions: list[str] = Field(max_length=12)
    alias_decisions: list[AliasDecision] = Field(max_length=30)
    corrections: list[Correction] = Field(max_length=MAX_CORRECTIONS)
    contradictions: list[Contradiction] = Field(max_length=8)


class PartReview(BaseModel):
    """The assessment of one connected part of a draft reviewed in parts."""

    model_config = ConfigDict(extra="forbid")
    operation_refs: list[str]
    label: Label
    rationale: str
    questions: list[str] = Field(default_factory=list)
    alias_decisions: list[AliasDecision] = Field(default_factory=list)
    corrections: list[Correction | LegacyCorrection] = Field(default_factory=list)
    contradictions: list[Contradiction] = Field(default_factory=list)


class Answer(BaseModel):
    """A curator's answer to the reviewer's questions, written only by the server."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    questions: list[str]
    answer: str = Field(min_length=1, max_length=6000)
    answered_by: str
    answered_at: str = Field(default_factory=timestamps.now)
    #: What a curation agent checked in the product; a person's answer has none.
    evidence: list[Evidence] = Field(default_factory=list, max_length=MAX_EVIDENCE)


def automatic_answers(answers: Sequence[Answer]) -> int:
    """How many of the latest answers in a row a model or a curation agent
    gave, the ones it backed with evidence; a person's answer ends the run."""
    count = 0
    for answer in reversed(answers):
        if not (answer.answered_by.startswith("model:") or answer.evidence):
            break
        count += 1
    return count


class ReviewRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _retired_mode(cls, body: object) -> object:
        """A run saved under `review-and-apply` applied only while a separate
        switch was on. The run does not record the switch, so it counts as
        applying only when it shows that it acted: it recorded an
        authoritative review or an outcome."""
        if isinstance(body, dict) and body.get("mode") == "review-and-apply":
            acted = (
                body.get("review_id") is not None
                or body.get("application", "unapplied") != "unapplied"
            )
            return {**body, "mode": "auto-apply" if acted else "review-only"}
        return body

    run_id: str
    draft_id: str
    status: Literal["running", "completed", "failed"] = "running"
    mode: Mode
    draft_revision: int
    #: `agent` when an external agent reviews it (`model` is then None and
    #: `reviewer_id` the agent's principal once it submits).
    provider: Literal["claude", "openai", "agent"] | None = None
    model: str | None = None
    prompt: ai_prompts.Reference | None = None
    reasoning_effort: ReasoningEffort | None = None
    reviewer_id: str | None = None
    settings_revision: int | None = None
    model_settings_revision: int | None = None
    review_id: str | None = None
    stale: bool = False
    knowledge_preconditions: list[Precondition] = Field(default_factory=list)
    label: Label | None = None
    rationale: str | None = None
    questions: list[str] = Field(default_factory=list)
    alias_decisions: list[AliasDecision] = Field(default_factory=list)
    corrections: list[Correction | LegacyCorrection] = Field(default_factory=list)
    contradictions: list[Contradiction] = Field(default_factory=list)
    #: Each part's own assessment when the draft was reviewed in parts;
    #: empty when it was reviewed whole.
    parts: list[PartReview] = Field(default_factory=list)
    attempt: int = 1
    retries: int = 0
    #: Reviews in a row started automatically after refreshed alias suggestions.
    refreshes: int = 0
    previous_failure: str | None = None
    answers: list[Answer] = Field(default_factory=list)
    application: Application = "unapplied"
    detail: str | None = None
    started_at: str = Field(default_factory=timestamps.now)
    finished_at: str | None = None
    progress_at: str | None = None


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS draft_review_runs (
            id TEXT PRIMARY KEY,
            draft_id TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            body_json TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS draft_review_run_active
        ON draft_review_runs(draft_id) WHERE status = 'running';
    """)
    _fail_paused_runs(conn)


def _fail_paused_runs(conn: sqlite3.Connection) -> None:
    """v0.3.0 and v0.4.0 paused a review at the monthly AI budget. Such a run
    becomes an ordinary failed one. Delete when the upgrade floor passes the
    first release holding this rewrite."""
    conn.execute(
        "UPDATE draft_review_runs SET status = 'failed', "
        "body_json = json_set(body_json, '$.status', 'failed') "
        "WHERE status = 'paused'"
    )
    conn.execute(
        "UPDATE drafts SET review_assessment_json = "
        "json_set(review_assessment_json, '$.status', 'failed') "
        "WHERE json_extract(review_assessment_json, '$.status') = 'paused'"
    )


def latest(conn: sqlite3.Connection, draft_id: str) -> ReviewRun | None:
    row = conn.execute(
        "SELECT review_assessment_json, revision FROM drafts WHERE id = ?", (draft_id,)
    ).fetchone()
    if row is None or row["review_assessment_json"] is None:
        return None
    run = ReviewRun.model_validate_json(row["review_assessment_json"])
    run.stale = run.draft_revision != row["revision"]
    return run


def get(conn: sqlite3.Connection, run_id: str) -> ReviewRun:
    row = conn.execute(
        "SELECT r.body_json, d.revision FROM draft_review_runs r "
        "JOIN drafts d ON d.id = r.draft_id WHERE r.id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        raise ValueError("draft review run not found")
    run = ReviewRun.model_validate_json(row["body_json"])
    run.stale = run.draft_revision != row["revision"]
    return run


def save(conn: sqlite3.Connection, run: ReviewRun) -> None:
    run.progress_at = timestamps.now()
    body = run.model_dump_json()
    conn.execute(
        "INSERT INTO draft_review_runs(id, draft_id, status, body_json) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "status = excluded.status, body_json = excluded.body_json",
        (run.run_id, run.draft_id, run.status, body),
    )
    conn.execute(
        "UPDATE drafts SET review_assessment_json = ? WHERE id = ?",
        (body, run.draft_id),
    )


WAITING_FOR_PERSON = "Waiting for a person to answer the reviewer's questions."
HELD_FOR_CURATOR = (
    "Waiting for a curator: the reviewer suggests corrections, which are "
    "never applied automatically under the clean-approvals policy."
)
WAITING_FOR_AGENT = (
    "Waiting for an external agent to claim the review (claim_agent_task, "
    "kind draft_review)."
)


def new(draft_id: str, mode: Mode, revision: int) -> ReviewRun:
    return ReviewRun(
        run_id="drv_" + uuid.uuid4().hex[:12],
        draft_id=draft_id,
        mode=mode,
        draft_revision=revision,
    )


def reconcile(
    conn: sqlite3.Connection,
    run: ReviewRun,
    committed: Callable[[str], bool] | None = None,
) -> bool:
    if run.review_id is None:
        return False
    application = conn.execute(
        "SELECT id, status FROM draft_applications WHERE review_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (run.review_id,),
    ).fetchone()
    if application and (
        application["status"] == "committed"
        or (committed is not None and committed(application["id"]))
    ):
        run.application = "applied"
        run.detail = "Application committed; recovered from its durable receipt."
    else:
        row = conn.execute(
            "SELECT outcome FROM draft_reviews WHERE id = ?", (run.review_id,)
        ).fetchone()
        if row is not None and row["outcome"] == "needs_context":
            run.application = "needs_human"
            run.detail = WAITING_FOR_PERSON
        elif row is not None and row["outcome"] == "rejected":
            run.application = "rejected"
            run.detail = "Draft rejection committed; recovered from its review record."
        else:
            return False
    run.status = "completed"
    return True


def mark_orphaned(
    conn: sqlite3.Connection,
    committed: Callable[[str], bool] | None = None,
    waiting: Set[str] = frozenset(),
) -> None:
    """Fail runs a restart interrupted. Runs in `waiting` are an outside
    agent's to finish and keep running."""
    rows = conn.execute(
        "SELECT body_json FROM draft_review_runs WHERE status = 'running'"
    ).fetchall()
    for row in rows:
        run = ReviewRun.model_validate_json(row["body_json"])
        if run.run_id in waiting:
            continue
        run.status = "failed"
        run.detail = (
            "Review interrupted by restart; retried automatically while review is on."
        )
        if run.review_id:
            run.detail = (
                "Review interrupted; inspect the authoritative review and "
                "recover its application with apply_reviewed_draft."
            )
        reconcile(conn, run, committed)
        run.finished_at = timestamps.now()
        save(conn, run)
    conn.commit()


def serialized_assessment(
    body: str | None, revision: int
) -> dict[str, JsonValue] | None:
    if body is None:
        return None
    run = ReviewRun.model_validate_json(body)
    run.stale = run.draft_revision != revision
    return run.model_dump(mode="json")


class BacklogJob(BaseModel):
    """An admin's review of the backlog, one draft at a time, oldest first.
    It lives in this process: a restart ends it, and starting it again
    picks up the drafts still waiting."""

    status: Literal["running", "paused", "finished"] = "running"
    used_tokens: int = 0
    reviewed: int = 0
    remaining: int = 0
    detail: str | None = None
    started_at: str = Field(default_factory=timestamps.now)
    finished_at: str | None = None
