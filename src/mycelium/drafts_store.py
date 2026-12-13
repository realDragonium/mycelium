"""Drafts database — separate SQLite file from the substrate.

A draft is a queue of substrate operations a drafter (or anyone passing
an explicit `draft_id`) wants to apply. The substrate isn't touched
until a curator approves the draft, at which point the ops are replayed
all-or-nothing as the curator's principal.

Why a separate file: drafts are pending, possibly-incorrect work, kept off
the substrate so it never carries half-applied changes. The file is not
disposable, though: it also holds the work built on the substrate (generated
documents and their revisions, documentation runs, plans and maintenance
decisions) and the AI usage ledger. Cleaning up drafts must leave those alone.

State model — terminal-timestamp style, no `status` column. A draft's
status is derived from which timestamp is set:
    open      — submitted_at, decided_at all NULL
    submitted — submitted_at set, decided_at NULL
    approved  — decided_at set, decision = 'approved'
    rejected  — decided_at set, decision = 'rejected'
    withdrawn — decided_at set, decision = 'withdrawn'
"""

from __future__ import annotations

import json as _json
import logging
import sqlite3
import uuid as _uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from . import errors, timestamps
from .connections import ConnectionProvider
from .connections import connect as connect
from .link_authoring import reject_entity_statement_additions
from .prompt_defaults import UPGRADE_AUTHOR

if TYPE_CHECKING:  # the record shape is the server's review contract
    from .server.draft_review import DraftReviewRecord

logger = logging.getLogger(__name__)

DRAFTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_runs (
    id TEXT PRIMARY KEY,
    requested_by TEXT,
    source TEXT,
    system TEXT,
    status TEXT NOT NULL CHECK(status IN ('queued','running','agent','done','failed')),
    attempt INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT,
    draft_id TEXT,
    alias_draft_id TEXT,
    submitted_for_review INTEGER NOT NULL DEFAULT 0,
    title TEXT,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS ingest_recent ON ingest_runs(requested_by, updated_at DESC);

-- A drafter's pending change set. One open draft per MCP session;
-- additional drafts arrive via explicit start (not in v1) or by the
-- prior open one being submitted.
CREATE TABLE IF NOT EXISTS drafts (
    id           TEXT PRIMARY KEY,
    title        TEXT,
    created_at   TEXT NOT NULL,
    created_by   TEXT,
    session_id   TEXT,
    revision     INTEGER NOT NULL DEFAULT 0,
    source_repository TEXT,
    source_pull_request INTEGER,
    source_merged_commit TEXT,
    source_workflow_run_id INTEGER,
    source_workflow_run_attempt INTEGER,
    submitted_at TEXT,
    decided_at   TEXT,
    decided_by   TEXT,
    decision     TEXT CHECK (decision IN ('approved', 'rejected', 'withdrawn')),
    review_assessment_json TEXT,
    review_evidence TEXT
);
CREATE INDEX IF NOT EXISTS drafts_session ON drafts (session_id);
CREATE INDEX IF NOT EXISTS drafts_creator ON drafts (created_by);
CREATE UNIQUE INDEX IF NOT EXISTS drafts_source ON drafts (created_by,
    source_repository, source_pull_request, source_merged_commit,
    source_workflow_run_id, source_workflow_run_attempt)
    WHERE source_repository IS NOT NULL;
-- Each queued tool call as one row. `kind` matches the substrate tool's
-- function name (e.g. 'upsert_statement'). `payload_json` carries the
-- kwargs the tool would have been called with (minus `draft_id`). `seq`
-- is per-draft and assigned monotonically — used both for ordering at
-- approve-time and as the addressable handle for removing/editing an op.
CREATE TABLE IF NOT EXISTS draft_ops (
    id           TEXT PRIMARY KEY,
    draft_id     TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    provenance_json TEXT,
    evidence_json TEXT,
    created_at   TEXT NOT NULL,
    created_by   TEXT,
    UNIQUE (draft_id, seq)
);
CREATE INDEX IF NOT EXISTS draft_ops_draft ON draft_ops (draft_id);

CREATE TRIGGER IF NOT EXISTS draft_ops_revision_insert
AFTER INSERT ON draft_ops
BEGIN
    UPDATE drafts SET revision = revision + 1 WHERE id = NEW.draft_id;
END;
CREATE TRIGGER IF NOT EXISTS draft_ops_revision_update
AFTER UPDATE OF payload_json ON draft_ops
BEGIN
    UPDATE drafts SET revision = revision + 1 WHERE id = NEW.draft_id;
END;
CREATE TRIGGER IF NOT EXISTS draft_ops_revision_delete
AFTER DELETE ON draft_ops
BEGIN
    UPDATE drafts SET revision = revision + 1 WHERE id = OLD.draft_id;
END;

CREATE TABLE IF NOT EXISTS draft_reviews (
    id                 TEXT PRIMARY KEY,
    draft_id           TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    outcome            TEXT NOT NULL CHECK (
        outcome IN ('accepted', 'refined', 'rejected', 'needs_context')
    ),
    rationale          TEXT NOT NULL,
    draft_revision     INTEGER NOT NULL,
    preconditions_json TEXT NOT NULL,
    unresolved_json    TEXT NOT NULL,
    reviewed_at        TEXT NOT NULL,
    reviewed_by        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS draft_reviews_draft ON draft_reviews (draft_id, reviewed_at);

CREATE TABLE IF NOT EXISTS draft_applications (
    id             TEXT PRIMARY KEY,
    draft_id       TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    review_id      TEXT NOT NULL REFERENCES draft_reviews(id),
    status         TEXT NOT NULL CHECK (status IN ('claimed', 'committed', 'failed')),
    claimed_at     TEXT NOT NULL,
    finished_at    TEXT,
    claimed_by     TEXT NOT NULL,
    result_json    TEXT,
    failure        TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS draft_application_active
ON draft_applications (draft_id) WHERE status IN ('claimed', 'committed');

-- Decisions a person or an agent made on a draft, in order. Reopening clears
-- the draft's own decision fields, so this is where earlier ones stay.
CREATE TABLE IF NOT EXISTS draft_decisions (
    id               TEXT PRIMARY KEY,
    draft_id         TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    action           TEXT NOT NULL CHECK (
        action IN ('approved', 'rejected', 'reopened', 'needs_context')
    ),
    decided_by       TEXT NOT NULL,
    decided_at       TEXT NOT NULL,
    reason           TEXT,
    evidence_json    TEXT NOT NULL,
    corrections_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS draft_decisions_draft ON draft_decisions (draft_id, decided_at);
"""

#: A record for the curator, not a tool call: replay skips it.
ALIAS_SUGGESTION_KIND = "alias_suggestion"


class DraftSource(TypedDict):
    repository: str
    pull_request: int
    merged_commit: str
    workflow_run_id: int
    workflow_run_attempt: int


class Evidence(BaseModel):
    """What the draft's creator saw in the product that supports one
    operation: where, a short excerpt, and what it shows."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["code", "ui", "doc", "media", "other"]
    #: A screenshot or recording uploaded with `create_media_upload`; it is
    #: attached to what the operation writes when the draft is applied.
    media_id: str | None = Field(default=None, pattern=r"^med_[0-9a-f]{12}$")
    #: Repository-relative file path.
    path: str | None = Field(default=None, max_length=300)
    #: A line or line range in `path`, such as `12` or `12-30`.
    lines: str | None = Field(default=None, pattern=r"^[0-9]+(-[0-9]+)?$")
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")
    url: str | None = Field(default=None, max_length=500, pattern=r"^https?://\S+$")
    #: A statement of this knowledge base the excerpt quotes.
    statement_id: str | None = Field(default=None, max_length=100, pattern=r"^stm_\S+$")
    #: A draft whose review evidence the excerpt quotes.
    draft_id: str | None = Field(default=None, pattern=r"^drf_[0-9a-f]{12}$")
    excerpt: str = Field(default="", max_length=1500)
    #: One line saying what the excerpt shows.
    claim: str = Field(min_length=1, max_length=200, pattern=r"^[^\n]+$")

    @model_validator(mode="after")
    def _located(self) -> Self:
        if (self.kind == "media") != (self.media_id is not None):
            raise ValueError("media evidence, and only media evidence, has a media_id")
        located = (self.path, self.url, self.media_id, self.statement_id, self.draft_id)
        if all(place is None for place in located):
            raise ValueError("evidence needs a path or a url")
        if self.path is not None and (
            self.path.startswith("/") or ".." in self.path.split("/")
        ):
            raise ValueError("path must be relative to the repository root")
        if self.lines is not None and self.path is None:
            raise ValueError("lines need a path")
        return self


#: Most evidence items one operation may carry.
MAX_EVIDENCE = 5


class StaleDraftRevisionError(errors.Conflict):
    pass


class ActiveApplicationError(errors.Conflict):
    pass


# --- per-thread connection provider -----------------------------------------
#
# Each thread (a request thread, or a background run worker) holds its
# OWN drafts connection, opened lazily against the configured path (see
# `ConnectionProvider`). WAL gives every reader a committed snapshot, so the
# worker finalizing a run and an HTTP thread reading drafts never contend on
# one connection object. `server.init()` calls `configure()` once; unit tests
# pin a single :memory: connection with `use_connection()`.

_provider: ConnectionProvider[str] = ConnectionProvider("drafts", connect)


def configure(db_path: Path | str) -> None:
    """Point the provider at the drafts DB file. Threads (re)open lazily."""
    _provider.configure(str(db_path))


def connection() -> sqlite3.Connection:
    """The calling thread's drafts connection."""
    return _provider.connection()


def is_configured() -> bool:
    return _provider.is_configured()


def use_connection(conn: sqlite3.Connection) -> None:
    """Pin `conn` as this thread's drafts connection (for :memory: / unit tests)."""
    _provider.use(conn)


def reset() -> None:
    """Forget the configured path and this thread's connection (test isolation)."""
    _provider.reset()


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(DRAFTS_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(ingest_runs)")}
    for column in ("title", "summary"):
        if column not in columns:
            conn.execute(f"ALTER TABLE ingest_runs ADD COLUMN {column} TEXT")
    from . import ai_usage, draft_review_store

    draft_review_store.migrate(conn)
    ai_usage.migrate(conn)
    withdraw_empty_server_drafts(conn)
    conn.commit()


def withdraw_empty_server_drafts(conn: sqlite3.Connection) -> int:
    """Withdraw open drafts with no operations that no person, agent or
    repository created: earlier builds' automations opened them and added
    nothing. Empty drafts someone created stay theirs."""
    withdrawn = conn.execute(
        "UPDATE drafts SET decided_at = ?, decided_by = ?, decision = 'withdrawn' "
        "WHERE decided_at IS NULL AND submitted_at IS NULL AND created_by IS NULL "
        "AND source_repository IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM draft_ops o WHERE o.draft_id = drafts.id)",
        (_now(), UPGRADE_AUTHOR),
    ).rowcount
    if withdrawn:
        logger.warning("withdrew %d empty drafts the server had left open", withdrawn)
    return withdrawn


def status_for(row: sqlite3.Row) -> str:
    """Derive a draft's status from its terminal timestamps + decision."""
    if row["decided_at"]:
        return row["decision"] or "withdrawn"
    if row["submitted_at"]:
        return "submitted"
    return "open"


# --- helpers used by the @tool redirect path + HTTP API ------------------


def _now() -> str:
    return timestamps.now()


def create_draft(
    conn: sqlite3.Connection,
    *,
    created_by: str | None,
    session_id: str | None,
    title: str | None = None,
) -> str:
    draft_id = "drf_" + _uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO drafts (id, title, created_at, created_by, session_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (draft_id, title, _now(), created_by, session_id),
    )
    return draft_id


def find_open_session_draft(
    conn: sqlite3.Connection, session_id: str, created_by: str
) -> sqlite3.Row | None:
    """Return `created_by`'s currently-open draft for this MCP session, or
    None if there isn't one yet. Open == submitted_at IS NULL AND
    decided_at IS NULL.

    Matching on the creator as well as the session is what keeps a session
    id from acting as a bearer credential: it is minted by the transport,
    travels in a header, and is not bound to the principal that obtained
    it, so a caller presenting someone else's session id gets their own
    draft rather than write access to that person's."""
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM drafts WHERE session_id = ? AND created_by = ? "
        "  AND submitted_at IS NULL AND decided_at IS NULL "
        "ORDER BY created_at DESC LIMIT 1",
        (session_id, created_by),
    ).fetchone()
    return row


def list_drafts_by_creator(
    conn: sqlite3.Connection, creator: str | None
) -> list[sqlite3.Row]:
    """All drafts created by `creator`, newest first."""
    return conn.execute(
        "SELECT * FROM drafts WHERE created_by = ? ORDER BY created_at DESC",
        (creator,),
    ).fetchall()


_DRAFT_STATUS_FILTERS = {
    "all": "",
    "open": "WHERE submitted_at IS NULL AND decided_at IS NULL",
    "submitted": "WHERE submitted_at IS NOT NULL AND decided_at IS NULL",
    "approved": "WHERE decision = 'approved'",
    "rejected": "WHERE decision = 'rejected'",
    "withdrawn": "WHERE decision = 'withdrawn'",
}


def list_drafts(conn: sqlite3.Connection, status: str = "all") -> list[sqlite3.Row]:
    """All drafts newest first, filtered by review status. Status is virtual
    (see `status_for`): open/submitted derive from the lifecycle timestamps,
    the rest match the recorded decision."""
    where = _DRAFT_STATUS_FILTERS[status]
    return conn.execute(
        f"SELECT * FROM drafts {where} ORDER BY created_at DESC"
    ).fetchall()


#: What a list view shows of a draft's review assessment. A whole assessment
#: runs to tens of kilobytes, so listing every draft with it reads, parses and
#: sends megabytes.
_ASSESSMENT_SUMMARY = ("run_id", "status", "label", "application", "draft_revision")


def draft_counts(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT COUNT(*) FILTER (WHERE submitted_at IS NULL) AS open,
               COUNT(*) FILTER (WHERE submitted_at IS NOT NULL) AS submitted,
               COUNT(*) FILTER (
                   WHERE submitted_at IS NOT NULL
                     AND json_extract(review_assessment_json, '$.status') = 'completed'
                     AND json_extract(review_assessment_json, '$.application') = 'needs_human'
               ) AS questions
        FROM drafts WHERE decided_at IS NULL
        """
    ).fetchone()
    return dict(row)


DraftQueue = Literal[
    "all", "active", "completed", "questions", "corrections", "attention"
]


def draft_queue(
    conn: sqlite3.Connection,
    queue: DraftQueue,
    page: int,
    q: str,
    authors: dict[str, str],
    submitted_only: bool,
) -> dict[str, object]:
    size = 50
    q = q.strip().lower()
    params = {
        "q": q,
        "authors": _json.dumps(
            [uid for uid, name in authors.items() if q and q in name.lower()]
        ),
        "size": size,
        "offset": (page - 1) * size,
        "submitted": submitted_only,
    }
    source = """
        WITH candidates AS (
            SELECT id, created_at, coalesce(decision, CASE WHEN submitted_at IS NULL
                THEN 'open' ELSE 'submitted' END) AS state,
                CASE WHEN decided_at IS NULL AND submitted_at IS NOT NULL AND
                   json_extract(review_assessment_json,'$.status')='completed' THEN
                   CASE json_extract(review_assessment_json,'$.application')
                       WHEN 'needs_human' THEN 'questions'
                       WHEN 'held' THEN CASE WHEN revision=json_extract(review_assessment_json,'$.draft_revision')
                           THEN 'corrections' END
                   END
                END AS attention
            FROM drafts d WHERE :q='' OR instr(lower(id),:q) OR instr(lower(title),:q)
                OR instr(lower(coalesce(created_by,'ingest')),:q)
                OR created_by IN (SELECT value FROM json_each(:authors))
                OR instr(state,:q)
                OR EXISTS (SELECT 1 FROM draft_ops o WHERE o.draft_id=d.id AND instr(lower(o.payload_json),:q))
                OR EXISTS (SELECT 1 FROM draft_applications a WHERE a.draft_id=d.id
                    AND a.status='committed' AND instr(lower(a.result_json),:q))
        )"""
    counts = dict(
        conn.execute(
            source
            + """
        SELECT count(*) AS total, count(*) FILTER (WHERE state='open') AS open,
           count(*) FILTER (WHERE state='submitted') AS submitted,
           count(*) FILTER (WHERE attention='questions') AS questions,
           count(*) FILTER (WHERE attention='corrections') AS corrections,
           coalesce(sum((SELECT count(*) FROM draft_ops WHERE draft_id=c.id))
                    FILTER (WHERE state='open'), 0) AS operations
        FROM candidates c""",
            params,
        ).fetchone()
    )
    condition = {
        "all": "1",
        "active": "state IN ('open','submitted')",
        "completed": "state NOT IN ('open','submitted')",
        "attention": "attention IS NOT NULL",
        "questions": "attention='questions'",
        "corrections": "attention='corrections'",
    }[queue]
    ids = [
        row[0]
        for row in conn.execute(
            source
            + f"""
        SELECT id FROM candidates WHERE {condition} AND (NOT :submitted OR state='submitted')
        ORDER BY attention IS NOT NULL DESC, created_at DESC, id DESC LIMIT :size OFFSET :offset""",
            params,
        )
    ]
    rows = {str(d["id"]): d for d in list_draft_summaries(conn, ids=ids)}
    return {
        "drafts": [
            {**rows[i], "author": authors.get(str(rows[i]["created_by"]))}
            for i in ids
            if i in rows
        ],
        "counts": counts,
        "size": size,
    }


def list_draft_summaries(
    conn: sqlite3.Connection,
    status: str = "all",
    *,
    label: str | None = None,
    application: str | None = None,
    created_by: str | None = None,
    ids: list[str] | None = None,
) -> list[dict[str, JsonValue]]:
    """`list_drafts`, serialized as `serialize_draft` would but without review
    evidence and with only a summary of each review assessment, optionally
    only those whose latest assessment has `label` or `application`."""
    where = _DRAFT_STATUS_FILTERS[status]
    if ids is not None:
        where += (
            " AND " if where else " WHERE "
        ) + "id IN (SELECT value FROM json_each(:ids))"
    paths = ", ".join(f"'$.{key}'" for key in _ASSESSMENT_SUMMARY)
    rows = conn.execute(
        f"""
        SELECT id, title, created_at, created_by, session_id, revision,
               source_repository, source_pull_request, source_merged_commit,
               source_workflow_run_id, source_workflow_run_attempt,
               submitted_at, decided_at, decided_by, decision,
               (SELECT COUNT(*) FROM draft_ops o WHERE o.draft_id = drafts.id) AS op_count,
               json_extract(review_assessment_json, {paths}) AS assessment
        FROM drafts {where}
        ORDER BY created_at DESC
        """,
        {"ids": _json.dumps(ids)},
    ).fetchall()
    summaries = []
    for row in rows:
        if created_by is not None and row["created_by"] != created_by:
            continue
        assessment = None
        if row["assessment"] is not None:
            run_id, run_status, run_label, run_application, revision = _json.loads(
                row["assessment"]
            )
            assessment = {
                "run_id": run_id,
                "status": run_status,
                "label": run_label,
                "application": run_application,
                "stale": revision != row["revision"],
            }
        if label is not None and (assessment is None or assessment["label"] != label):
            continue
        if application is not None and (
            assessment is None or assessment["application"] != application
        ):
            continue
        summaries.append(
            {
                **_draft_fields(row),
                "op_count": row["op_count"],
                "review_assessment": assessment,
            }
        )
    return summaries


def get_draft(conn: sqlite3.Connection, draft_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM drafts WHERE id = ?", (draft_id,)
    ).fetchone()
    return row


def current_revision(conn: sqlite3.Connection, draft_id: str) -> int:
    """The revision of a draft the caller knows exists, e.g. one it just updated."""
    row = get_draft(conn, draft_id)
    assert row is not None
    return int(row["revision"])


def get_draft_snapshot(
    conn: sqlite3.Connection, draft_id: str
) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
    """Read a draft and its operations from one SQLite snapshot."""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN")
    try:
        row = get_draft(conn, draft_id)
        ops = list_ops(conn, draft_id) if row is not None else []
        return row, ops
    finally:
        if owns_transaction:
            conn.rollback()


def find_draft_by_source(
    conn: sqlite3.Connection, creator: str, source: DraftSource
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM drafts WHERE created_by = ? AND source_repository = ? "
        "AND source_pull_request = ? AND source_workflow_run_id = ? "
        "AND source_workflow_run_attempt = ? AND source_merged_commit = ?",
        (
            creator,
            source["repository"],
            source["pull_request"],
            source["workflow_run_id"],
            source["workflow_run_attempt"],
            source["merged_commit"],
        ),
    ).fetchone()
    return row


def _check_revision(row: sqlite3.Row, expected_revision: int | None) -> None:
    if expected_revision is not None and row["revision"] != expected_revision:
        raise StaleDraftRevisionError(
            f"draft revision is {row['revision']}; expected {expected_revision}"
        )


def _check_no_active_application(conn: sqlite3.Connection, draft_id: str) -> None:
    if active_application(conn, draft_id) is not None:
        raise ActiveApplicationError(
            f"draft '{draft_id}' has an active reviewed application"
        )


def set_source(
    conn: sqlite3.Connection,
    draft_id: str,
    source: DraftSource,
    *,
    expected_revision: int | None = None,
) -> int:
    _check_no_active_application(conn, draft_id)
    values = (
        source["repository"],
        source["pull_request"],
        source["merged_commit"],
        source["workflow_run_id"],
        source["workflow_run_attempt"],
    )
    revision_clause = "" if expected_revision is None else " AND revision = ?"
    params: tuple[object, ...] = (*values, draft_id, *values)
    if expected_revision is not None:
        params = (*params, expected_revision)
    cur = conn.execute(
        "UPDATE drafts SET source_repository = ?, source_pull_request = ?, "
        "source_merged_commit = ?, source_workflow_run_id = ?, "
        "source_workflow_run_attempt = ?, revision = revision + 1 WHERE id = ? "
        "AND decided_at IS NULL "
        "AND NOT (source_repository IS ? AND source_pull_request IS ? "
        "AND source_merged_commit IS ? AND source_workflow_run_id IS ? "
        "AND source_workflow_run_attempt IS ?)" + revision_clause,
        params,
    )
    row = get_draft(conn, draft_id)
    if row is None:
        raise ValueError(f"draft '{draft_id}' not found")
    if cur.rowcount == 0:
        _check_revision(row, expected_revision)
        if row["decided_at"] is not None:
            raise ValueError(f"cannot attach source to a {status_for(row)} draft")
    return int(row["revision"])


def add_op(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    kind: str,
    payload: dict[str, JsonValue],
    created_by: str | None,
    provenance: dict[str, JsonValue] | None = None,
) -> int:
    """Append an op to a draft; returns the new seq number. Caller must
    have already verified the draft is open — this function does not
    re-check (callers vary in how they want to report the failure)."""
    _check_no_active_application(conn, draft_id)
    if kind == "add_links":
        reject_entity_statement_additions(payload.get("links"))
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM draft_ops WHERE draft_id = ?",
        (draft_id,),
    ).fetchone()
    seq = int(row["next"])
    op_id = "op_" + _uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO draft_ops (id, draft_id, seq, kind, payload_json, "
        "                       provenance_json, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            op_id,
            draft_id,
            seq,
            kind,
            _json.dumps(payload),
            _json.dumps(provenance) if provenance is not None else None,
            _now(),
            created_by,
        ),
    )
    return seq


def list_ops(conn: sqlite3.Connection, draft_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM draft_ops WHERE draft_id = ? ORDER BY seq",
            (draft_id,),
        ).fetchall()
    )


def remove_op(
    conn: sqlite3.Connection,
    draft_id: str,
    operation_ref: str,
    *,
    expected_revision: int | None = None,
) -> int | None:
    """Remove one operation of an undecided draft. Returns the draft's new
    revision, or None when the draft is decided or holds no such operation."""
    _editable_op_kind(conn, draft_id, operation_ref)
    return _change_op(
        conn, "DELETE FROM draft_ops", (), draft_id, operation_ref, expected_revision
    )


def update_op_payload(
    conn: sqlite3.Connection,
    draft_id: str,
    operation_ref: str,
    payload: dict[str, JsonValue],
    *,
    expected_revision: int | None = None,
) -> int | None:
    """Replace one operation's payload on an undecided draft. Returns as
    `remove_op` does."""
    if _editable_op_kind(conn, draft_id, operation_ref) == "add_links":
        reject_entity_statement_additions(payload.get("links"))
    return _change_op(
        conn,
        "UPDATE draft_ops SET payload_json = ?",
        (_json.dumps(payload),),
        draft_id,
        operation_ref,
        expected_revision,
    )


def _editable_op_kind(
    conn: sqlite3.Connection, draft_id: str, operation_ref: str
) -> str | None:
    _check_no_active_application(conn, draft_id)
    row = conn.execute(
        "SELECT kind FROM draft_ops WHERE draft_id = ? AND id = ?",
        (draft_id, operation_ref),
    ).fetchone()
    if row is None:
        return None
    if row["kind"] == ALIAS_SUGGESTION_KIND:
        raise ValueError(
            "Decide alias suggestions on the alias suggestion review screen."
        )
    return str(row["kind"])


def _change_op(
    conn: sqlite3.Connection,
    statement: str,
    values: tuple[object, ...],
    draft_id: str,
    operation_ref: str,
    expected_revision: int | None,
) -> int | None:
    revision_clause = "" if expected_revision is None else " AND revision = ?"
    revision = () if expected_revision is None else (expected_revision,)
    changed = conn.execute(
        statement + " WHERE draft_id = ? AND id = ? AND EXISTS ("
        "SELECT 1 FROM drafts WHERE id = ? AND decided_at IS NULL"
        + revision_clause
        + ")",
        (*values, draft_id, operation_ref, draft_id, *revision),
    ).rowcount
    if not changed:
        draft = get_draft(conn, draft_id)
        if draft is not None:
            _check_revision(draft, expected_revision)
        return None
    return current_revision(conn, draft_id)


def set_op_evidence(
    conn: sqlite3.Connection,
    draft_id: str,
    operation_ref: str,
    evidence: Sequence[Evidence],
    *,
    expected_revision: int,
) -> int:
    """Replace one operation's evidence and return the draft's new revision,
    which makes any earlier assessment stale."""
    row = get_draft(conn, draft_id)
    if row is None:
        raise ValueError(f"draft '{draft_id}' not found")
    _check_revision(row, expected_revision)
    if len(evidence) > MAX_EVIDENCE:
        raise ValueError(f"at most {MAX_EVIDENCE} evidence items per operation")
    stored = (
        _json.dumps([e.model_dump(exclude_none=True) for e in evidence])
        if evidence
        else None
    )
    changed = conn.execute(
        "UPDATE draft_ops SET evidence_json = ? WHERE draft_id = ? AND id = ?",
        (stored, draft_id, operation_ref),
    ).rowcount
    if not changed:
        raise ValueError(f"operation '{operation_ref}' not found in draft '{draft_id}'")
    conn.execute("UPDATE drafts SET revision = revision + 1 WHERE id = ?", (draft_id,))
    return current_revision(conn, draft_id)


def set_submitted(conn: sqlite3.Connection, draft_id: str) -> None:
    conn.execute(
        "UPDATE drafts SET submitted_at = ? WHERE id = ? AND submitted_at IS NULL",
        (_now(), draft_id),
    )


def set_decision(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    decision: str,
    by: str | None,
    application_id: str | None = None,
) -> None:
    from . import (
        alias_suggestions,  # local import: suggestion records depend on this store
    )

    if alias_suggestions.pending(list_ops(conn, draft_id)):
        raise ValueError(
            "Review alias suggestions individually before closing this draft."
        )
    if decision not in ("approved", "rejected", "withdrawn"):
        raise ValueError(f"invalid decision: {decision}")
    active = active_application(conn, draft_id)
    if active is not None and active["id"] != application_id:
        raise ActiveApplicationError(
            f"draft '{draft_id}' has an active reviewed application"
        )
    conn.execute(
        "UPDATE drafts SET decided_at = ?, decided_by = ?, decision = ? "
        "WHERE id = ? AND decided_at IS NULL",
        (_now(), by, decision, draft_id),
    )


DecisionAction = Literal["approved", "rejected", "reopened", "needs_context"]


class DecisionNote(TypedDict):
    """Who decided a draft, why, and on what evidence, for its decision log."""

    by: str
    reason: str | None
    evidence: list[Evidence]
    #: The corrections made before an approval, as recorded.
    corrections: list[dict[str, object]]


def decision_note(
    by: str,
    reason: str | None = None,
    evidence: Sequence[Evidence] = (),
    corrections: Sequence[BaseModel] = (),
) -> DecisionNote:
    return {
        "by": by,
        "reason": reason,
        "evidence": list(evidence),
        "corrections": [c.model_dump(mode="json") for c in corrections],
    }


def record_decision(
    conn: sqlite3.Connection,
    draft_id: str,
    action: DecisionAction,
    note: DecisionNote,
) -> None:
    conn.execute(
        "INSERT INTO draft_decisions (id, draft_id, action, decided_by, decided_at, "
        "reason, evidence_json, corrections_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "dec_" + _uuid.uuid4().hex[:12],
            draft_id,
            action,
            note["by"],
            _now(),
            note["reason"],
            _json.dumps(
                [e.model_dump(mode="json", exclude_none=True) for e in note["evidence"]]
            ),
            _json.dumps(note["corrections"]),
        ),
    )


def list_decisions(
    conn: sqlite3.Connection, draft_id: str
) -> list[dict[str, JsonValue]]:
    rows = conn.execute(
        "SELECT * FROM draft_decisions WHERE draft_id = ? ORDER BY decided_at, rowid",
        (draft_id,),
    ).fetchall()
    return [
        {
            "action": row["action"],
            "decided_by": row["decided_by"],
            "decided_at": row["decided_at"],
            "reason": row["reason"],
            "evidence": _json.loads(row["evidence_json"]),
            "corrections": _json.loads(row["corrections_json"]),
        }
        for row in rows
    ]


def reopen(conn: sqlite3.Connection, draft_id: str) -> None:
    """Return a rejected draft to `submitted`."""
    conn.execute(
        "UPDATE drafts SET decided_at = NULL, decided_by = NULL, decision = NULL "
        "WHERE id = ? AND decision = 'rejected'",
        (draft_id,),
    )


def create_review(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    outcome: str,
    rationale: str,
    draft_revision: int,
    preconditions: Sequence[Mapping[str, object]],
    unresolved_questions: list[str],
    reviewed_by: str,
    review_id: str | None = None,
) -> str:
    if review_id is None:
        review_id = "rev_" + _uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO draft_reviews (id, draft_id, outcome, rationale, "
        "draft_revision, preconditions_json, unresolved_json, reviewed_at, "
        "reviewed_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            review_id,
            draft_id,
            outcome,
            rationale,
            draft_revision,
            _json.dumps(preconditions, sort_keys=True),
            _json.dumps(unresolved_questions),
            _now(),
            reviewed_by,
        ),
    )
    return review_id


def get_review(conn: sqlite3.Connection, review_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM draft_reviews WHERE id = ?", (review_id,)
    ).fetchone()
    return row


def list_reviews(conn: sqlite3.Connection, draft_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM draft_reviews WHERE draft_id = ? ORDER BY reviewed_at, rowid",
        (draft_id,),
    ).fetchall()


def list_applications(conn: sqlite3.Connection, draft_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM draft_applications WHERE draft_id = ? ORDER BY claimed_at, rowid",
        (draft_id,),
    ).fetchall()


def active_application(conn: sqlite3.Connection, draft_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM draft_applications WHERE draft_id = ? "
        "AND status IN ('claimed', 'committed') ORDER BY claimed_at DESC LIMIT 1",
        (draft_id,),
    ).fetchone()
    return row


def applied_records(conn: sqlite3.Connection, draft_id: str) -> list[dict[str, str]]:
    """Link to the actual targets, including IDs assigned during batch replay."""
    application = active_application(conn, draft_id)
    if (
        application is None
        or application["status"] != "committed"
        or not application["result_json"]
    ):
        return []
    records: dict[str, str] = {}
    for item in _json.loads(application["result_json"]).get("results", []):
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        if item["kind"] == "upsert_statements":
            for entry in result["results"]:
                if "statement_id" in entry:
                    records[entry["statement_id"]] = "statement"
        elif item["kind"] in ("upsert_statement", "patch_statement", "replace_text"):
            if "statement_id" in result:
                records[result["statement_id"]] = "statement"
        elif item["kind"] == "upsert_entity":
            records[result["entity_id"]] = "entity"
        elif item["kind"] == "merge_entities":
            records[result["into_entity_id"]] = "entity"
        elif item["kind"] == "merge_statements":
            records[result["into_id"]] = "statement"
    return [{"id": key, "kind": kind} for key, kind in records.items()]


def application_for_review(
    conn: sqlite3.Connection, draft_id: str, review_id: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM draft_applications WHERE draft_id = ? AND review_id = ? "
        "ORDER BY claimed_at DESC LIMIT 1",
        (draft_id, review_id),
    ).fetchone()
    return row


def claim_application(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    review_id: str,
    claimed_by: str,
) -> str:
    active = active_application(conn, draft_id)
    if active is not None:
        if active["review_id"] == review_id:
            return str(active["id"])
        raise ActiveApplicationError(
            f"draft '{draft_id}' already has an active application"
        )
    application_id = "app_" + _uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO draft_applications (id, draft_id, review_id, status, "
        "claimed_at, claimed_by) VALUES (?, ?, ?, 'claimed', ?, ?)",
        (application_id, draft_id, review_id, _now(), claimed_by),
    )
    return application_id


def finish_application(
    conn: sqlite3.Connection,
    application_id: str,
    *,
    status: str,
    result: Mapping[str, object] | None = None,
    failure: str | None = None,
) -> None:
    conn.execute(
        "UPDATE draft_applications SET status = ?, finished_at = ?, "
        "result_json = ?, failure = COALESCE(?, failure) WHERE id = ?",
        (
            status,
            _now(),
            _json.dumps(result) if result is not None else None,
            failure,
            application_id,
        ),
    )


def note_application_failure(
    conn: sqlite3.Connection, application_id: str, failure: str
) -> None:
    conn.execute(
        "UPDATE draft_applications SET failure = ? WHERE id = ?",
        (failure, application_id),
    )


def serialize_application(row: sqlite3.Row) -> dict[str, JsonValue]:
    return {
        "application_id": row["id"],
        "draft_id": row["draft_id"],
        "review_id": row["review_id"],
        "status": row["status"],
        "claimed_at": row["claimed_at"],
        "finished_at": row["finished_at"],
        "claimed_by": row["claimed_by"],
        "result": _json.loads(row["result_json"]) if row["result_json"] else None,
        "failure": row["failure"],
    }


def serialize_review(row: sqlite3.Row) -> DraftReviewRecord:
    return {
        "review_id": row["id"],
        "draft_id": row["draft_id"],
        "outcome": row["outcome"],
        "rationale": row["rationale"],
        "draft_revision": row["draft_revision"],
        "knowledge_preconditions": _json.loads(row["preconditions_json"]),
        "unresolved_questions": _json.loads(row["unresolved_json"]),
        "reviewed_at": row["reviewed_at"],
        "reviewed_by": row["reviewed_by"],
    }


def serialize_draft(
    row: sqlite3.Row,
    *,
    ops: list[sqlite3.Row] | None = None,
    decisions: list[dict[str, JsonValue]] | None = None,
) -> dict[str, JsonValue]:
    from . import draft_review_store

    out = {
        "review_evidence": row["review_evidence"],
        "review_assessment": draft_review_store.serialized_assessment(
            row["review_assessment_json"], row["revision"]
        ),
        **_draft_fields(row),
    }
    if ops is not None:
        out["ops"] = [serialize_op(o) for o in ops]
    if decisions is not None:
        out["decisions"] = decisions
    return out


def _draft_fields(row: sqlite3.Row) -> dict[str, JsonValue]:
    return {
        "id": row["id"],
        "title": row["title"],
        "status": status_for(row),
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "session_id": row["session_id"],
        "revision": row["revision"],
        "source": (
            {
                "repository": row["source_repository"],
                "pull_request": row["source_pull_request"],
                "merged_commit": row["source_merged_commit"],
                "workflow_run_id": row["source_workflow_run_id"],
                "workflow_run_attempt": row["source_workflow_run_attempt"],
            }
            if row["source_repository"] is not None
            else None
        ),
        "submitted_at": row["submitted_at"],
        "decided_at": row["decided_at"],
        "decided_by": row["decided_by"],
        "decision": row["decision"],
    }


def serialize_op(row: sqlite3.Row) -> dict[str, JsonValue]:
    return {
        "id": row["id"],
        "operation_ref": row["id"],
        "seq": row["seq"],
        "kind": row["kind"],
        "payload": _json.loads(row["payload_json"]),
        "provenance": (
            _json.loads(row["provenance_json"])
            if row["provenance_json"] is not None
            else None
        ),
        "evidence": (
            _json.loads(row["evidence_json"])
            if row["evidence_json"] is not None
            else []
        ),
        "created_at": row["created_at"],
        "created_by": row["created_by"],
    }
