"""Documentation-run and generated-document persistence in the drafts database.

Both tables live in the EXISTING drafts DB file (`mycelium-drafts.db`) because
documentation requests and their durable products are draft-side projection
state, not substrate truth. A run records what was asked and what happened; a
document records what currently exists and outlives any one run. Combining
them would make "is there already a page for this topic" depend on filtering
historical outcomes and guessing which run still represents the live page.

State uses terminal timestamps rather than a `status` column: a run is queued
until `started_at`, running until `finished_at`, then document_written,
document_superseded, nothing_written, or failed according to `outcome` and the
document's current `last_run_id`. Supersession is derived at read time because
the stored `outcome` is a closed record of what the run did, and another stored
copy of the same fact could disagree with the document table. `last_run_id` is
a soft reference with deliberately no FK, so a document survives disposable
run history. The guideline set, document type, and slug together are the stable
identity later runs update. A title-derived slug alone is too broad: unrelated
kinds of page routinely choose the same ordinary title. A request can also name
an anchor entity; the guideline set, document type, locale and anchor identify the
document before any run writes, so a repeat request revises it rather than
depending on the title the next run happens to choose. A run whose document
row is absent reads as `document_written`, not `document_superseded`, because
nothing replaced it and its `document_id` simply resolves to nothing. Even the
triple cannot distinguish unrelated same-titled pages within one kind, so a
write that would replace a stored body is refused rather than merged;
replacement is something a caller requests explicitly with `updates=` naming
the document and `replacing=` naming the body it expects to replace. A mistaken
match therefore cannot destroy a body the caller never saw. The refused run
wrote nothing and therefore does not report `document_written`.

Statement ids and the review record are JSON text columns rather than join
tables. Only the citations of reported live revisions are indexed for reverse lookup.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid as _uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from pydantic import HttpUrl, TypeAdapter

from . import agent_tasks, doc_plans, errors, locales, published_documents, timestamps

DOCUMENTATION_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS documentation_runs (
    id            TEXT PRIMARY KEY,
    prompt        TEXT NOT NULL,
    guideline_set TEXT,
    document_type TEXT,
    created_at    TEXT NOT NULL,
    created_by    TEXT,
    started_at    TEXT,
    finished_at   TEXT,
    outcome       TEXT CHECK (outcome IN ('document_written', 'nothing_written', 'failed')),
    document_id   TEXT,
    error         TEXT,
    draft_title   TEXT,
    draft_body    TEXT,
    matched_document_id TEXT,
    provider      TEXT,
    model         TEXT,
    reasoning_effort TEXT,
    target_document_id TEXT,
    target_revision INTEGER,
    result_revision INTEGER,
    profile_revisions TEXT NOT NULL DEFAULT '{}',
    profile_snapshot TEXT NOT NULL DEFAULT '{}',
    review_notes  TEXT,
    anchor_entity_id TEXT,
    -- Unused. Archives exported since v0.8.4 carry it, and a restore refuses
    -- a column the table lacks.
    revision_base TEXT CHECK (revision_base IN ('internal', 'destination')),
    draft_concept_links TEXT,
    draft_flows   TEXT,
    summary       TEXT,
    retry_of      TEXT,
    attempt       INTEGER NOT NULL DEFAULT 0,
    recovery      TEXT CHECK (recovery IN ('none', 'retried', 'gave_up')),
    recovery_note TEXT,
    delivery      TEXT CHECK (delivery IN ('none', 'publishing', 'published', 'failed')),
    delivery_error TEXT,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    restarts      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS documentation_runs_created ON documentation_runs (created_at);
CREATE INDEX IF NOT EXISTS documentation_runs_active ON documentation_runs (started_at) WHERE finished_at IS NULL;
"""

GENERATED_DOCUMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS generated_documents (
    id            TEXT PRIMARY KEY,
    slug          TEXT NOT NULL,
    title         TEXT NOT NULL,
    guideline_set TEXT NOT NULL DEFAULT '',
    document_type TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL,
    statement_ids TEXT NOT NULL DEFAULT '[]',
    review        TEXT NOT NULL DEFAULT '{}',
    delivery_destination TEXT,
    delivery_target TEXT,
    delivery_path        TEXT,
    delivery_reference   TEXT,
    delivery_content_revision TEXT,
    revision_source_content_revision TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_run_id   TEXT,
    current_revision INTEGER NOT NULL DEFAULT 1,
    published_revision INTEGER,
    delivery_binding TEXT,
    anchor_entity_id TEXT,
    pull_request_number INTEGER,
    pull_request_state TEXT CHECK (pull_request_state IN ('open', 'merged', 'closed')),
    pull_request_refreshed_at TEXT,
    live_url TEXT,
    live_revision INTEGER,
    publication_version INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS generated_documents_updated ON generated_documents (updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_identity
    ON generated_documents (guideline_set, document_type, slug);
"""

DOCUMENT_REVISIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS generated_document_revisions (
    document_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    parent_revision INTEGER,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    guideline_set TEXT NOT NULL,
    document_type TEXT NOT NULL,
    body TEXT NOT NULL,
    statement_ids TEXT NOT NULL,
    review TEXT NOT NULL,
    created_at TEXT NOT NULL,
    run_id TEXT,
    cited_statements TEXT,
    concept_links TEXT,
    flows TEXT,
    PRIMARY KEY (document_id, revision)
);
CREATE TABLE IF NOT EXISTS generated_document_deliveries (
    document_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    destination TEXT NOT NULL,
    binding TEXT,
    target TEXT NOT NULL,
    path TEXT NOT NULL,
    reference TEXT NOT NULL,
    content_revision TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (document_id, revision)
);
"""

OUTCOMES = ("document_written", "nothing_written", "failed")
#: The provider of a run an outside agent writes (`docgen.external`). It
#: never starts a worker, so it neither waits in nor counts against the
#: active-run limit, and a restart leaves it to its agent.
AGENT = "agent"


def body_digest(body: str) -> str:
    """Identify the body a caller believes it is replacing without retaining it."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def connect(db_path: Path | str) -> sqlite3.Connection:
    # Same settings as the drafts store — it is the same DB file.
    from . import drafts_store

    return drafts_store.connect(Path(db_path))


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(DOCUMENTATION_RUNS_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(documentation_runs)")}
    for column in ("request_key", "request_hash", "progress_at"):
        if column not in columns:
            conn.execute(f"ALTER TABLE documentation_runs ADD COLUMN {column} TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS documentation_request ON documentation_runs(request_key) WHERE request_key IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS documentation_retries ON documentation_runs(retry_of) WHERE retry_of IS NOT NULL"
    )
    conn.executescript(GENERATED_DOCUMENTS_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(generated_documents)")}
    for name, definition in (
        ("live_url", "TEXT"),
        ("live_revision", "INTEGER"),
        ("publication_version", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE generated_documents ADD COLUMN {name} {definition}"
            )
    conn.executescript(DOCUMENT_REVISIONS_SCHEMA)
    _migrate_locales(conn)
    from . import website_pages  # local import: it builds on this module

    website_pages.migrate(conn)
    _backfill_revisions(conn)
    backfill_locales(conn)
    backfill_delivery_receipts(conn)
    conn.commit()
    published_documents.migrate(conn)
    doc_plans.migrate(conn)
    agent_tasks.migrate(conn)
    from . import document_maintenance  # local import: it builds on this module

    document_maintenance.migrate(conn)
    conn.commit()


def _migrate_locales(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for table in (
            "documentation_runs",
            "generated_documents",
            "generated_document_revisions",
        ):
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if "locale" in columns:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN locale TEXT")
            if table == "generated_documents":
                conn.execute("ALTER TABLE generated_documents ADD COLUMN group_id TEXT")
                conn.execute("DROP INDEX IF EXISTS generated_documents_anchor")
            else:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN source_document_id TEXT")
                conn.execute(f"ALTER TABLE {table} ADD COLUMN source_revision INTEGER")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_anchor "
            "ON generated_documents (guideline_set, document_type, anchor_entity_id, ifnull(locale, '')) "
            "WHERE anchor_entity_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_group_locale "
            "ON generated_documents (group_id, ifnull(locale, ''))"
        )


def backfill_locales(conn: sqlite3.Connection) -> None:
    """Old archives and databases only know the language saved by each run."""
    if not conn.execute(
        "SELECT 1 FROM generated_documents WHERE group_id IS NULL LIMIT 1"
    ).fetchone():
        return
    recorded = conn.execute(
        "SELECT id, json_extract(profile_snapshot, '$.locale') FROM documentation_runs "
        "WHERE locale IS NULL AND profile_snapshot IS NOT NULL"
    ).fetchall()
    conn.executemany(
        "UPDATE documentation_runs SET locale = ? WHERE id = ?",
        (
            (locale, run)
            for run, raw in recorded
            if (locale := locales.from_storage(raw))
        ),
    )
    conn.execute(
        "UPDATE generated_document_revisions AS r SET locale = "
        "(SELECT locale FROM documentation_runs WHERE id = r.run_id) "
        "WHERE EXISTS (SELECT 1 FROM generated_documents d WHERE d.id = r.document_id AND d.group_id IS NULL)"
    )
    conn.execute(
        "UPDATE generated_documents AS d SET group_id = id, locale = "
        "(SELECT locale FROM generated_document_revisions WHERE document_id = d.id AND revision = d.current_revision) "
        "WHERE group_id IS NULL"
    )


class RevisionConflict(errors.Conflict):
    """The selected internal version is no longer the document head."""


PULL_REQUEST_STATES = ("open", "merged", "closed")


def _backfill_revisions(conn: sqlite3.Connection) -> None:
    """Give a document from before revisions its first one, and a run that
    wrote the current body the revision it wrote."""
    conn.execute(
        "INSERT OR IGNORE INTO generated_document_revisions "
        "(document_id, revision, slug, title, guideline_set, document_type, body, "
        "statement_ids, review, created_at, run_id) "
        "SELECT id, current_revision, slug, title, guideline_set, document_type, body, "
        "statement_ids, review, updated_at, last_run_id FROM generated_documents"
    )
    conn.execute(
        "UPDATE documentation_runs SET result_revision = "
        "(SELECT current_revision FROM generated_documents d WHERE d.id = documentation_runs.document_id AND d.last_run_id = documentation_runs.id) "
        "WHERE result_revision IS NULL AND outcome = 'document_written'"
    )


def backfill_delivery_receipts(conn: sqlite3.Connection) -> None:
    """Attribute complete legacy delivery metadata to a proven body version."""
    # A legacy receipt need not describe today's body. Only a matching Git blob
    # can establish which backfilled internal version was actually published.
    for row in conn.execute(
        "SELECT * FROM generated_documents WHERE delivery_content_revision IS NOT NULL AND published_revision IS NULL "
        "AND delivery_destination IS NOT NULL AND delivery_target IS NOT NULL "
        "AND delivery_path IS NOT NULL AND delivery_reference IS NOT NULL"
    ):
        body = row["body"].encode("utf-8")
        git_digest = hashlib.sha1(
            f"blob {len(body)}\0".encode() + body, usedforsecurity=False
        ).hexdigest()
        if git_digest == row["delivery_content_revision"]:
            conn.execute(
                "UPDATE generated_documents SET published_revision = current_revision WHERE id = ?",
                (row["id"],),
            )

    conn.execute(
        "INSERT OR IGNORE INTO generated_document_deliveries "
        "(document_id, revision, destination, binding, target, path, reference, content_revision, created_at) "
        "SELECT id, published_revision, delivery_destination, delivery_binding, delivery_target, delivery_path, delivery_reference, delivery_content_revision, NULL "
        "FROM generated_documents WHERE published_revision IS NOT NULL AND delivery_destination IS NOT NULL "
        "AND delivery_target IS NOT NULL AND delivery_path IS NOT NULL AND delivery_reference IS NOT NULL AND delivery_content_revision IS NOT NULL"
    )


def require_revision(
    conn: sqlite3.Connection, document_id: str, expected_revision: int
) -> sqlite3.Row:
    row = get_document(conn, document_id)
    if row is None:
        raise ValueError("generated document not found")
    if expected_revision < 1 or row["current_revision"] != expected_revision:
        raise RevisionConflict("The document has changed. Reload it before continuing.")
    return row


_REVISIONS = (
    "SELECT r.*, d.group_id FROM generated_document_revisions r "
    "JOIN generated_documents d ON d.id = r.document_id "
)


def list_revisions(conn: sqlite3.Connection, document_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            _REVISIONS + "WHERE r.document_id = ? ORDER BY revision DESC",
            (document_id,),
        )
    )


def get_revision(
    conn: sqlite3.Connection, document_id: str, revision: int
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        _REVISIONS + "WHERE r.document_id = ? AND revision = ?",
        (document_id, revision),
    ).fetchone()
    return row


def serialize_revision(
    row: sqlite3.Row, *, include_body: bool = True
) -> dict[str, object]:
    result: dict[str, object] = {
        "document_id": row["document_id"],
        "revision": row["revision"],
        "parent_revision": row["parent_revision"],
        "group_id": row["group_id"],
        **_language(row),
        "slug": row["slug"],
        "title": row["title"],
        "guideline_set": row["guideline_set"],
        "document_type": row["document_type"],
        "statement_ids": json.loads(row["statement_ids"]),
        "review": json.loads(row["review"]),
        "created_at": row["created_at"],
        "run_id": row["run_id"],
        "chars": len(row["body"]),
    }
    if include_body:
        result["body"] = row["body"]
        result.update(links_and_flows(row))
    return result


def links_and_flows(row: sqlite3.Row) -> dict[str, object]:
    """What a revision's body refers to: `concept_links`, each the name as
    written and the concept it matched, and `flows`, each a placed flow's
    definition and drawing. Both empty for a revision without them."""
    return {
        "concept_links": json.loads(row["concept_links"] or "[]"),
        "flows": json.loads(row["flows"] or "[]"),
    }


def _delivery_status(row: sqlite3.Row) -> str:
    """What the reader should do next: publish, wait for review, or nothing.

    A newer internal revision outranks the pull request's fate, because the
    next step is publishing it whatever happened to the last one.
    """
    if row["published_revision"] != row["current_revision"]:
        return "changes_pending" if row["delivery_destination"] else "unpublished"
    if row["pull_request_state"] in ("merged", "closed"):
        return str(row["pull_request_state"])
    return "published"


def _language(row: sqlite3.Row) -> dict[str, object]:
    return {
        "locale": row["locale"],
        "source_document_id": row["source_document_id"],
        "source_revision": row["source_revision"],
    }


def _audience(snapshot: str | None) -> dict[str, str] | None:
    if snapshot is None:
        return None
    audience: object = json.loads(snapshot)
    fields = ("id", "name", "scope")
    if not isinstance(audience, dict) or not all(
        isinstance(audience.get(key), str) for key in fields
    ):
        return None
    return {key: audience[key] for key in fields}


def _publication_metadata(row: sqlite3.Row) -> dict[str, object]:
    return {
        "publication_version": row["publication_version"],
        "publication": None
        if row["live_url"] is None
        else {
            "url": row["live_url"],
            "revision": row["live_revision"],
            "audience": _audience(row["live_audience"]),
        },
    }


def _website_page(row: sqlite3.Row) -> dict[str, object]:
    from . import website_pages  # local import: it builds on this module

    return website_pages.metadata(row)


def _revision_metadata(row: sqlite3.Row) -> dict[str, object]:
    number = row["pull_request_number"]
    return {
        **_language(row),
        "group_id": row["group_id"],
        "source_current_revision": row["source_current_revision"],
        "translation_outdated": row["source_revision"]
        != row["source_current_revision"],
        **_publication_metadata(row),
        **_website_page(row),
        "audience": _audience(row["current_audience"]),
        "current_revision": row["current_revision"],
        "published_revision": row["published_revision"],
        "delivery_status": _delivery_status(row),
        "delivery_coordinates": json.loads(row["delivery_target"])
        if row["delivery_target"]
        else None,
        "pull_request": None
        if number is None
        else {
            "number": number,
            "url": row["delivery_reference"],
            "state": row["pull_request_state"],
            "refreshed_at": row["pull_request_refreshed_at"],
        },
        "anchor_entity_id": row["anchor_entity_id"],
    }


def _document_superseded(row: sqlite3.Row) -> bool:
    """A missing document row is not supersession because nothing replaced it.
    An existing row is superseded when its current writer differs, including no run.

    Gated on the same outcome `status_for` gates on, and the single place that
    decision is made: a run that never wrote cannot lose a page it never owned,
    and a boolean derived apart from the status could contradict it.
    """
    return (
        bool(row["finished_at"])
        and row["outcome"] == "document_written"
        and row["document_id"] is not None
        and bool(row["document_exists"])
        and row["document_last_run_id"] != row["id"]
    )


def status_for(row: sqlite3.Row) -> str:
    """Derive a run's status from its timestamps, outcome, and current document.
    The row must come from `get_run` or `list_runs`.
    """
    required_columns = (
        "finished_at",
        "started_at",
        "outcome",
        "id",
        "document_id",
        "document_exists",
        "document_last_run_id",
        "provider",
    )
    missing_columns = [
        column for column in required_columns if column not in row.keys()
    ]
    if missing_columns:
        raise ValueError(
            f"row is missing required columns: {', '.join(missing_columns)}; "
            "row must come from get_run or list_runs"
        )

    if row["finished_at"]:
        if _document_superseded(row):
            return "document_superseded"
        return row["outcome"] or "failed"
    if row["provider"] == AGENT:
        return "waiting_for_agent"
    if row["started_at"]:
        return "running"
    return "queued"


def _now() -> str:
    return timestamps.now()


class RunRequest(NamedTuple):
    key: str
    digest: str


def run_request(
    owner: str | None,
    request_id: str | None,
    *inputs: object,
    locale: str | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
) -> RunRequest | None:
    if request_id is None:
        return None
    if not request_id.strip() or len(request_id) > 128:
        raise ValueError("request_id must be nonempty and at most 128 characters")
    # Preserve the digest of requests made before locales were supported.
    if (locale, source_document_id, source_revision) != (None, None, None):
        inputs += (locale, source_document_id, source_revision)
    return RunRequest(
        json.dumps([owner, request_id]),
        hashlib.sha256(json.dumps(inputs).encode()).hexdigest(),
    )


def prior_run(
    conn: sqlite3.Connection,
    request: RunRequest | None = None,
    retry_of: str | None = None,
) -> str | None:
    if retry_of is not None:
        row = conn.execute(
            "SELECT id FROM documentation_runs WHERE retry_of=? ORDER BY rowid DESC LIMIT 1",
            (retry_of,),
        ).fetchone()
        return str(row[0]) if row else None
    if request is None:
        return None
    row = conn.execute(
        "SELECT id, request_hash FROM documentation_runs WHERE request_key=?",
        (request.key,),
    ).fetchone()
    if row and row[1] != request.digest:
        raise errors.Conflict(
            "That request ID was already used for a different documentation request."
        )
    return str(row[0]) if row else None


def create_run(
    conn: sqlite3.Connection,
    *,
    prompt: str,
    guideline_set: str | None = None,
    document_type: str | None = None,
    created_by: str | None,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    target_document_id: str | None = None,
    target_revision: int | None = None,
    locale: str | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
    anchor_entity_id: str | None = None,
    review_notes: Sequence[Mapping[str, object]] = (),
    retry_of: str | None = None,
    attempt: int = 0,
    request: RunRequest | None = None,
) -> str:
    run_id = "drn_" + _uuid.uuid4().hex[:12]
    with conn:
        if target_document_id is not None:
            if target_revision is None:
                raise ValueError(
                    "target_revision is required for a document revision run"
                )
            conn.execute("BEGIN IMMEDIATE")
            require_revision(conn, target_document_id, target_revision)
        conn.execute(
            "INSERT INTO documentation_runs "
            "(id, prompt, guideline_set, document_type, created_at, created_by, provider, model, reasoning_effort, target_document_id, target_revision, anchor_entity_id, review_notes, retry_of, attempt, request_key, request_hash, locale, source_document_id, source_revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                prompt,
                guideline_set,
                document_type,
                _now(),
                created_by,
                provider,
                model,
                reasoning_effort,
                target_document_id,
                target_revision,
                anchor_entity_id,
                json.dumps(list(review_notes)) if review_notes else None,
                retry_of,
                attempt,
                request.key if request else None,
                request.digest if request else None,
                locale,
                source_document_id,
                source_revision,
            ),
        )
        if retry_of:
            _follow_retry(conn, retry_of, run_id)
    return run_id


def _follow_retry(conn: sqlite3.Connection, run_id: str, retry_id: str) -> None:
    """Point what followed a run that wrote nothing, its plan item or its
    automatic revision, at the run retrying it."""
    conn.execute(
        "UPDATE documentation_runs SET recovery = 'retried' "
        "WHERE id = ? AND recovery IS NULL",
        (run_id,),
    )
    conn.execute(
        "UPDATE documentation_plan_items SET run_id = ? WHERE run_id = ?",
        (retry_id, run_id),
    )
    conn.execute(
        "UPDATE document_maintenance SET run_id = ? WHERE run_id = ?",
        (retry_id, run_id),
    )


def readmit_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    guideline_set: str | None,
    document_type: str | None,
    provider: str | None,
    model: str | None,
    reasoning_effort: str | None,
    target_document_id: str | None,
    target_revision: int | None,
) -> None:
    """Refresh an unfinished run's admission details without changing its identity."""
    with conn:
        if target_document_id is not None:
            if target_revision is None:
                raise ValueError(
                    "target_revision is required for a document revision run"
                )
            conn.execute("BEGIN IMMEDIATE")
            require_revision(conn, target_document_id, target_revision)
        cur = conn.execute(
            "UPDATE documentation_runs SET guideline_set = ?, document_type = ?, "
            "provider = ?, model = ?, reasoning_effort = ?, "
            "target_document_id = ?, target_revision = ? "
            "WHERE id = ? AND finished_at IS NULL",
            (
                guideline_set,
                document_type,
                provider,
                model,
                reasoning_effort,
                target_document_id,
                target_revision,
                run_id,
            ),
        )
        if cur.rowcount == 0:
            raise LookupError(f"unfinished documentation run not found: {run_id}")


def mark_started(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    guideline_set: str | None = None,
    document_type: str | None = None,
) -> None:
    """Stamp the run as started, and record what it resolved.

    Two callers, in that order, and both are this function because they are
    the same fact arriving in two parts. The executor calls it as it spawns
    the worker, which is what makes the row count against the concurrency
    bound before anything else can be admitted; the run calls it again once it
    has settled which guideline set and document type it is writing against,
    which it cannot know until it has read the prompt.

    So `started_at` is written once (COALESCE keeps the first stamp — the
    moment the run was admitted, not the moment it finished deciding) while
    the two names are last-non-null-wins. A finished run is left alone: its
    outcome is already recorded and nothing may reopen it.
    """
    conn.execute(
        "UPDATE documentation_runs SET started_at = COALESCE(started_at, ?), "
        "guideline_set = COALESCE(?, guideline_set), "
        "document_type = COALESCE(?, document_type) "
        "WHERE id = ? AND finished_at IS NULL",
        (_now(), guideline_set, document_type, run_id),
    )
    conn.commit()


def record_progress(
    conn: sqlite3.Connection, run_id: str, summary: Mapping[str, object]
) -> None:
    """Replace a running run's summary with the latest one."""
    conn.execute(
        "UPDATE documentation_runs SET summary = ?, progress_at=? WHERE id = ? AND finished_at IS NULL",
        (json.dumps(summary), _now(), run_id),
    )
    conn.commit()


def cancel_run(
    conn: sqlite3.Connection, run_id: str, *, actor_id: str | None, is_admin: bool
) -> None:
    reason = "Documentation request cancelled."
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = get_run(conn, run_id)
        if row is None or (not is_admin and row["created_by"] != actor_id):
            raise ValueError(f"documentation run not found: {run_id}")
        if row["finished_at"] and row["error"] == reason and row["recovery"] == "none":
            return
        if (
            row["finished_at"]
            or row["result_revision"] is not None
            or row["provider"] != AGENT
        ):
            raise ValueError(
                "Only waiting external documentation runs can be cancelled."
            )
        now = _now()
        tasks = conn.execute(
            "SELECT kind, CASE WHEN status = 'claimed' AND expires_at <= ? "
            "THEN 'waiting' ELSE status END AS status FROM agent_tasks "
            "WHERE subject_id = ? AND finished_at IS NULL ORDER BY kind",
            (now, run_id),
        )
        if [(task["kind"], task["status"]) for task in tasks] not in (
            [("documentation", "waiting")],
            [("document_review", "waiting"), ("documentation", "in_review")],
        ):
            raise ValueError("The writer or review must be waiting and unclaimed.")
        conn.execute(
            "UPDATE agent_tasks SET status = 'failed', error = ?, finished_at = ?, "
            "updated_at = ?, claimed_by = NULL, expires_at = NULL "
            "WHERE subject_id = ? AND finished_at IS NULL",
            (reason, now, now, run_id),
        )
        conn.execute(
            "UPDATE documentation_runs SET finished_at = ?, outcome = 'nothing_written', "
            "error = ?, recovery = 'none', recovery_note = ?, "
            "summary = json_set(summary, '$.activity', NULL) WHERE id = ?",
            (now, reason, reason, run_id),
        )


def finish_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    outcome: str,
    document_id: str | None = None,
    error: str | None = None,
    draft_title: str | None = None,
    draft_body: str | None = None,
    draft_concept_links: Sequence[Mapping[str, object]] | None = None,
    draft_flows: Sequence[Mapping[str, object]] | None = None,
    matched_document_id: str | None = None,
    summary: Mapping[str, object] | None = None,
) -> None:
    """Close a run, keeping the text of a draft the review gate turned down.

    The draft lands here rather than in `generated_documents` because it is a
    record of the attempt, not a document. Nothing that serves documents to a
    reader can reach it, which is what makes keeping refused text safe.

    The draft's concept links and flows stay only with a draft body. Given
    None they stay as the run holds them.

    Without a final `summary`, the last progress summary stays, minus what
    the run was doing: a run that crashed still shows what it had spent.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"invalid outcome: {outcome}")
    conn.execute(
        "UPDATE documentation_runs "
        "SET finished_at = ?, outcome = ?, document_id = ?, error = ?, "
        "draft_title = ?, draft_body = ?, "
        "draft_concept_links = CASE WHEN ?6 IS NULL THEN NULL "
        "ELSE COALESCE(?, draft_concept_links) END, "
        "draft_flows = CASE WHEN ?6 IS NULL THEN NULL "
        "ELSE COALESCE(?, draft_flows) END, "
        "matched_document_id = ?, "
        "summary = COALESCE(?, json_set(summary, '$.activity', NULL)) "
        "WHERE id = ? AND finished_at IS NULL",
        (
            _now(),
            outcome,
            document_id,
            error,
            draft_title,
            draft_body,
            _json_list(draft_concept_links),
            _json_list(draft_flows),
            matched_document_id,
            None if summary is None else json.dumps(summary),
            run_id,
        ),
    )
    conn.commit()


def _json_list(items: Sequence[Mapping[str, object]] | None) -> str | None:
    return None if items is None else json.dumps([dict(item) for item in items])


def draft_links_and_flows(row: sqlite3.Row) -> dict[str, object]:
    """What a run's draft body refers to, shaped as `links_and_flows`."""
    return {
        "concept_links": json.loads(row["draft_concept_links"] or "[]"),
        "flows": json.loads(row["draft_flows"] or "[]"),
    }


# A queued run's place in line, 1 being next: runs start in admission order.
_RUN_COLUMNS = (
    "SELECT r.*, d.id IS NOT NULL AS document_exists, "
    "d.last_run_id AS document_last_run_id, "
    "CASE WHEN r.started_at IS NULL AND r.finished_at IS NULL "
    "AND r.provider IS NOT 'agent' THEN ("
    "SELECT COUNT(*) FROM documentation_runs AS q "
    "WHERE q.started_at IS NULL AND q.finished_at IS NULL "
    "AND q.provider IS NOT 'agent' AND q.rowid <= r.rowid"
    ") END AS queue_position, "
    + agent_tasks.VIEW_SQL.format(subject="r.id")
    + " AS agent_task "
)


def get_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        _RUN_COLUMNS + "FROM documentation_runs AS r "
        "LEFT JOIN generated_documents AS d ON d.id = r.document_id "
        "WHERE r.id = ?",
        (run_id,),
    ).fetchone()
    return row


RunFilter = Literal["all", "active", "agent", "failed", "delivery_failed", "written"]


def run_page(
    conn: sqlite3.Connection, limit: int, offset: int, q: str, status: RunFilter
) -> tuple[list[sqlite3.Row], int]:
    condition = {
        "all": "1",
        "active": "r.finished_at IS NULL",
        "agent": "r.provider='agent' AND r.finished_at IS NULL",
        "failed": "r.outcome IN ('failed','nothing_written')",
        "delivery_failed": "r.delivery='failed'",
        "written": "r.outcome='document_written'",
    }[status]
    source = f"""FROM documentation_runs r
        LEFT JOIN generated_documents d ON d.id=r.document_id
        WHERE {condition} AND (:q='' OR instr(lower(r.prompt),:q) OR instr(lower(r.id),:q)
            OR instr(lower(r.guideline_set),:q) OR instr(lower(r.document_type),:q)
            OR instr(lower(d.title),:q) OR instr(lower(r.target_document_id),:q)
            OR instr(lower(r.document_id),:q))"""
    params = {"q": q.strip().lower(), "limit": limit, "offset": offset}
    total = conn.execute("SELECT COUNT(*) " + source, params).fetchone()[0]
    rows = conn.execute(
        _RUN_COLUMNS
        + source
        + " ORDER BY r.created_at DESC, r.id DESC LIMIT :limit OFFSET :offset",
        params,
    ).fetchall()
    return rows, total


def list_runs(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return run_page(conn, limit, 0, "", "all")[0]


def count_active(conn: sqlite3.Connection) -> int:
    """Only server workers occupy documentation slots."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM documentation_runs "
        "WHERE started_at IS NOT NULL AND finished_at IS NULL AND provider IS NOT 'agent'"
    ).fetchone()
    return int(row["n"])


def fail_unfinished(conn: sqlite3.Connection, error: str) -> int:
    """Fail every unfinished server-run document generation."""
    cur = conn.execute(
        "UPDATE documentation_runs "
        "SET finished_at = ?, outcome = 'failed', error = ?, "
        "summary = json_set(summary, '$.activity', NULL) "
        "WHERE finished_at IS NULL AND provider IS NOT 'agent'",
        (_now(), error),
    )
    conn.commit()
    return cur.rowcount


def document_written_by(conn: sqlite3.Connection, run_id: str) -> str | None:
    row = conn.execute(
        "SELECT document_id FROM generated_document_revisions "
        "WHERE run_id = ? ORDER BY revision DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return None if row is None else str(row["document_id"])


def reset_unfinished(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Reset unfinished server runs, counting a restart for each one that had
    started, and return them in admission order."""
    conn.execute(
        "UPDATE documentation_runs SET started_at = NULL, summary = NULL, "
        "restarts = restarts + (started_at IS NOT NULL) "
        "WHERE finished_at IS NULL AND provider IS NOT 'agent'"
    )
    conn.commit()
    return list(
        conn.execute(
            "SELECT * FROM documentation_runs "
            "WHERE finished_at IS NULL AND provider IS NOT 'agent' ORDER BY rowid"
        ).fetchall()
    )


def serialize_run(row: sqlite3.Row) -> dict[str, object]:
    """Serialize a run while deriving whether its document was superseded.

    Finished run rows are closed, so replacement cannot be copied back onto
    them. Reading the document's current writer also keeps that fact in one
    place instead of maintaining two rows that could disagree.
    """
    return {
        "id": row["id"],
        **_language(row),
        "prompt": row["prompt"],
        "provider": row["provider"],
        "model": row["model"],
        "reasoning_effort": row["reasoning_effort"],
        "guideline_set": row["guideline_set"],
        "document_type": row["document_type"],
        "status": status_for(row),
        "queue_position": row["queue_position"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "outcome": row["outcome"],
        "document_id": row["document_id"],
        "matched_document_id": row["matched_document_id"],
        "target_document_id": row["target_document_id"],
        "target_revision": row["target_revision"],
        "result_revision": row["result_revision"],
        "anchor_entity_id": row["anchor_entity_id"],
        "profile_revisions": json.loads(row["profile_revisions"]),
        "profile_snapshot": json.loads(row["profile_snapshot"]),
        "document_superseded": _document_superseded(row),
        "error": row["error"],
        "draft_chars": len(row["draft_body"] or ""),
        "summary": None if row["summary"] is None else json.loads(row["summary"]),
        "review_notes": json.loads(row["review_notes"]) if row["review_notes"] else [],
        "retry_of": row["retry_of"],
        "attempt": row["attempt"],
        "recovery": row["recovery"],
        "recovery_note": row["recovery_note"],
        "delivery": row["delivery"],
        "delivery_error": row["delivery_error"],
        "agent_task": None
        if (task := agent_tasks.parse_view(row["agent_task"])) is None
        else task.model_dump(),
    }


def serialize_run_detail(row: sqlite3.Row) -> dict[str, object]:
    """The listing shape plus the refused draft itself.

    Split from `serialize_run` for the reason the document shapes are split: a
    draft runs to kilobytes, and a caller listing runs wants to know what
    happened rather than to receive every document that was turned down.

    A refused draft holds the exposure violation that refused it, so gating it
    above a reader looks prudent and protects nothing. The draft is built from
    substrate statements, and `get_statements` is a reader tool; documents that
    passed review are reader-visible too. The exposure boundary is what may be
    published outside, not what a reader of this instance may see, and raising
    the gate here would put refused text further out of reach than both the
    statements it came from and the documents that passed.
    """
    return {
        **serialize_run(row),
        "draft_title": row["draft_title"],
        "draft_body": row["draft_body"],
        **{
            f"draft_{name}": value for name, value in draft_links_and_flows(row).items()
        },
    }


def _write_refusal(
    existing: sqlite3.Row | None,
    *,
    identity: tuple[str, str, str],
    body: str,
    run_id: str | None,
    updates: str | None,
    replacing: str | None,
) -> str | None:
    """Why this write must not land, or None when it may.

    The identity rule in one place, decided from values rather than from the
    database, so what counts as losing a body reads as one thing. A caller
    that named this document with a matching body expectation, a body already
    identical, and a new identity are the three ways a write may land.
    """
    guideline_set, document_type, slug = identity
    where = (
        f"(guideline_set={guideline_set!r}, "
        f"document_type={document_type!r}, slug={slug!r})"
    )
    document_id = None if existing is None else str(existing["id"])
    if updates is not None and replacing is None:
        return (
            "document write refused: a deliberate replacement must state the body "
            "it expects to replace; pass replacing=body_digest(stored_body) with "
            f"updates={updates!r}"
        )
    if replacing is not None and updates is None:
        return (
            "document write refused: replacing names an expected body, but without "
            "updates naming a document that expectation cannot be checked"
        )
    if updates is not None and updates != document_id:
        resolved = "no document" if document_id is None else f"document {document_id!r}"
        return (
            f"document write refused: updates={updates!r}, but identity "
            f"{where} resolved to {resolved}"
        )
    if updates is not None and existing is not None:
        # Naming the stored digest here would hand over the very evidence the
        # check exists to demand, so a refusal says only that the expectation
        # is wrong. The document's body is the one place to obtain it.
        if replacing != body_digest(existing["body"]):
            return (
                f"document write refused: document {document_id!r} does not hold "
                f"the body digest {replacing!r} the write expected; read the "
                "document and retry with the digest of what is stored"
            )
    # New identities lose nothing, deliberate updates passed the digest check
    # above, and identical bodies replace nothing.
    if existing is None or updates == document_id or existing["body"] == body:
        return None
    return (
        "document write refused because it would replace a stored body: "
        f"existing document {document_id!r} at identity {where} has "
        f"last_run_id={existing['last_run_id']!r}; the attempting run has "
        f"run_id={run_id!r}. To deliberately replace it, pass "
        f"updates={document_id!r} and replacing=body_digest(stored_body)"
    )


def _refuse_other_drawing(
    conn: sqlite3.Connection,
    existing: sqlite3.Row | None,
    concept_links: str | None,
    flows: str | None,
) -> None:
    """An identical body replaces nothing, but a reader also sees the concept
    links and flows stored beside it, and this write did not name the
    document."""
    if existing is None:
        return
    stored = conn.execute(
        "SELECT concept_links, flows FROM generated_document_revisions "
        "WHERE document_id = ? AND revision = ?",
        (existing["id"], existing["current_revision"]),
    ).fetchone()
    if stored is None or (stored["concept_links"], stored["flows"]) == (
        concept_links,
        flows,
    ):
        return
    raise ValueError(
        "document write refused because it would replace the concept links or "
        f"flows stored with document {existing['id']!r}; to deliberately replace "
        f"them, pass updates={existing['id']!r} and replacing=body_digest(stored_body)"
    )


def translation_source(
    conn: sqlite3.Connection,
    source_document_id: str | None,
    source_revision: int | None,
    target_id: str | None,
) -> sqlite3.Row | None:
    if source_document_id is None and source_revision is None:
        return None
    source: sqlite3.Row | None = conn.execute(
        "SELECT r.*, d.group_id, d.anchor_entity_id, "
        "json_extract(run.profile_snapshot, '$.audience.id') AS audience_id "
        "FROM generated_document_revisions r JOIN generated_documents d ON d.id = r.document_id "
        "LEFT JOIN documentation_runs run ON run.id = r.run_id "
        "WHERE r.document_id = ? AND r.revision = ?",
        (source_document_id, source_revision),
    ).fetchone()
    if source is None:
        raise ValueError(
            "Give a source_document_id and an existing source_revision together."
        )
    if target_id is not None:
        target = get_document(conn, target_id)
        if (
            target is None
            or source_document_id == target_id
            or target["group_id"] != source["group_id"]
        ):
            raise ValueError(
                "The translation source must be another locale of this document."
            )
    return source


def _revision_language(
    existing: sqlite3.Row,
    updates: str | None,
    locale: str | None,
    source_document_id: str | None,
    source_revision: int | None,
) -> tuple[str | None, str | None, int | None]:
    if locale != existing["locale"] and (
        updates is None or (locale is not None and existing["locale"] is not None)
    ):
        raise ValueError(
            "A document cannot change locale. Request a translation instead."
        )
    if source_document_id is None:
        source_document_id, source_revision = (
            existing["source_document_id"],
            existing["source_revision"],
        )
    return locale or existing["locale"], source_document_id, source_revision


def upsert_document(
    conn: sqlite3.Connection,
    *,
    slug: str,
    title: str,
    body: str,
    guideline_set: str | None = None,
    document_type: str | None = None,
    statement_ids: list[str] | None = None,
    review: dict[str, object] | None = None,
    run_id: str | None = None,
    updates: str | None = None,
    replacing: str | None = None,
    expected_revision: int | None = None,
    anchor_entity_id: str | None = None,
    locale: str | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
    cited_statements: Mapping[str, str] | None = None,
    concept_links: Sequence[Mapping[str, object]] = (),
    flows: Sequence[Mapping[str, object]] = (),
) -> str:
    """Write content while preserving metadata a partial writer omits.

    Omitted statement ids, review, and run id keep their stored values; explicit
    empty collections still clear them. Guideline set and document type identify
    the page, so omitting them selects the unresolved ``('', '')`` page instead
    of blanking content. This matches `mark_started`'s last-non-null behaviour,
    which the full-replace version of this function contradicted.

    A finer title-derived key still collapses unrelated pages that happen to
    share a title, so replacing another run's body is refused rather than
    merged. New documents and identical bodies need no replacement authority.
    For every deliberate replacement, `updates` says which document and
    `replacing` says which body; the write is refused if the stored body has
    moved on since the caller read it.

    An anchor or translation creates a document under its own identity. Its title may
    still produce a slug another document holds; a numbered slug keeps the two
    apart, since an anchored document is known not to be that one. A run's
    write takes the anchor the run holds now rather than the one it started
    with: merging or deleting the entity meanwhile re-points or clears it.

    `concept_links` and `flows` belong to this body and are stored with the
    revision as given: a write that omits them stores a revision without any.
    """
    slug = slug.strip()
    title = title.strip()
    if not slug:
        raise ValueError("slug is required")
    if not title:
        raise ValueError("title is required")
    guideline_set = guideline_set or ""
    document_type = document_type or ""

    # sqlite3's legacy isolation level leaves the read outside a transaction
    # unless one is opened explicitly; another writer must not interleave here.
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (
            run_id is not None
            and conn.execute(
                "SELECT 1 FROM documentation_runs WHERE id = ? AND provider = ? "
                "AND finished_at IS NOT NULL",
                (run_id, AGENT),
            ).fetchone()
        ):
            raise ValueError("This external documentation run is already closed.")
        existing = conn.execute(
            _DOCUMENTS
            + "WHERE d.guideline_set = ? AND d.document_type = ? AND d.slug = ?",
            (guideline_set, document_type, slug),
        ).fetchone()
        if expected_revision is not None:
            if updates is None:
                raise ValueError(
                    "expected_revision requires an explicit document target"
                )
            require_revision(conn, updates, expected_revision)
        locale = locales.normalize(locale) if locale is not None else None
        source = translation_source(conn, source_document_id, source_revision, updates)
        group_id = None
        if updates is None and (anchor_entity_id is not None or source is not None):
            if source is not None:
                anchor_entity_id = source["anchor_entity_id"]
                translation_pair(conn, source, guideline_set, document_type, locale)
                group_id = source["group_id"]
            else:
                if run_id is not None and anchor_entity_id is not None:
                    anchor_entity_id = _run_anchor(conn, run_id, anchor_entity_id)
                require_free_anchor(
                    conn, guideline_set, document_type, anchor_entity_id
                )
            slug = _free_slug(conn, guideline_set, document_type, slug)
            existing = None
        elif anchor_entity_id is not None:
            raise ValueError("an anchor identifies a new document only")
        elif existing is not None:
            locale, source_document_id, source_revision = _revision_language(
                existing, updates, locale, source_document_id, source_revision
            )
        refusal = _write_refusal(
            existing,
            identity=(guideline_set, document_type, slug),
            body=body,
            run_id=run_id,
            updates=updates,
            replacing=replacing,
        )
        if refusal is not None:
            raise ValueError(refusal)
        links_json = _json_list(concept_links or None)
        flows_json = _json_list(flows or None)
        _refuse_other_drawing(
            conn, None if updates else existing, links_json, flows_json
        )
        now = _now()
        if existing is None:
            document_id = "gdc_" + _uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO generated_documents "
                "(id, slug, title, guideline_set, document_type, body, "
                "statement_ids, review, "
                "created_at, updated_at, last_run_id, anchor_entity_id, group_id, locale) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id,
                    slug,
                    title,
                    guideline_set,
                    document_type,
                    body,
                    json.dumps(
                        list(statement_ids) if statement_ids is not None else []
                    ),
                    json.dumps(review if review is not None else {}),
                    now,
                    now,
                    run_id,
                    anchor_entity_id,
                    group_id or document_id,
                    locale,
                ),
            )
        else:
            document_id = str(existing["id"])
            conn.execute(
                "UPDATE generated_documents "
                "SET title = ?, body = ?, statement_ids = ?, review = ?, "
                "updated_at = ?, last_run_id = ? WHERE id = ?",
                (
                    title,
                    body,
                    existing["statement_ids"]
                    if statement_ids is None
                    else json.dumps(list(statement_ids)),
                    existing["review"] if review is None else json.dumps(review),
                    now,
                    existing["last_run_id"] if run_id is None else run_id,
                    document_id,
                ),
            )
        revision = 1 if existing is None else int(existing["current_revision"]) + 1
        conn.execute(
            "UPDATE generated_documents SET current_revision = ?, locale = ? WHERE id = ?",
            (revision, locale, document_id),
        )
        conn.execute(
            "INSERT INTO generated_document_revisions "
            "(document_id, revision, parent_revision, slug, title, guideline_set, document_type, body, "
            "statement_ids, review, created_at, run_id, cited_statements, "
            "concept_links, flows, locale, source_document_id, source_revision) "
            "SELECT id, current_revision, ?, slug, title, guideline_set, document_type, body, "
            "statement_ids, review, updated_at, last_run_id, ?, ?, ?, locale, ?, ? "
            "FROM generated_documents WHERE id = ?",
            (
                revision - 1 if revision > 1 else None,
                None
                if cited_statements is None
                else json.dumps(dict(cited_statements)),
                links_json,
                flows_json,
                source_document_id,
                source_revision,
                document_id,
            ),
        )
        if run_id is not None:
            conn.execute(
                "UPDATE documentation_runs SET result_revision = ? WHERE id = ?",
                (revision, run_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return document_id


def translation_pair(
    conn: sqlite3.Connection,
    source: sqlite3.Row,
    guideline_set: str | None,
    document_type: str | None,
    locale: str | None,
) -> tuple[str, str]:
    if guideline_set not in (None, source["guideline_set"]) or document_type not in (
        None,
        source["document_type"],
    ):
        raise ValueError("A translation must use the source profile and template.")
    if locale is None:
        raise ValueError("A translation requires a locale.")
    if conn.execute(
        "SELECT 1 FROM generated_documents WHERE group_id = ? AND locale = ?",
        (source["group_id"], locale),
    ).fetchone():
        raise ValueError("This locale already exists. Revise that document instead.")
    return source["guideline_set"], source["document_type"]


def require_free_anchor(
    conn: sqlite3.Connection, guideline_set: str, document_type: str, anchor: str | None
) -> None:
    """A second locale must explicitly name its group, even after an anchor merge."""
    if anchor is not None:
        held = conn.execute(
            "SELECT id FROM generated_documents WHERE guideline_set = ? AND document_type = ? AND anchor_entity_id = ?",
            (guideline_set, document_type, anchor),
        ).fetchone()
        if held:
            raise ValueError(
                f"document write refused: document {held['id']!r} already holds "
                f"anchor {anchor!r} for ({guideline_set!r}, {document_type!r}); "
                "revise that document instead or name its source revision for a translation"
            )


def _free_slug(
    conn: sqlite3.Connection, guideline_set: str, document_type: str, slug: str
) -> str:
    candidate, number = slug, 1
    while conn.execute(
        "SELECT 1 FROM generated_documents "
        "WHERE guideline_set = ? AND document_type = ? AND slug = ?",
        (guideline_set, document_type, candidate),
    ).fetchone():
        number += 1
        candidate = f"{slug}-{number}"
    return candidate


def _run_anchor(conn: sqlite3.Connection, run_id: str, started_with: str) -> str | None:
    row = conn.execute(
        "SELECT anchor_entity_id FROM documentation_runs WHERE id = ?", (run_id,)
    ).fetchone()
    return started_with if row is None else row["anchor_entity_id"]


def documents_for_anchor(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    anchor_entity_id: str,
) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM generated_documents WHERE guideline_set = ? "
            "AND document_type = ? AND anchor_entity_id = ?",
            (guideline_set, document_type, anchor_entity_id),
        )
    )


def find_by_anchor(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    anchor_entity_id: str,
    locale: str | None = None,
) -> sqlite3.Row | None:
    rows = documents_for_anchor(conn, guideline_set, document_type, anchor_entity_id)
    if len(rows) == 1 and rows[0]["locale"] is None:
        return rows[0]
    return next((row for row in rows if row["locale"] == locale), None)


def linked_documents(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    entity_ids: Sequence[str],
    locale: str | None = None,
) -> dict[str, str]:
    """The document a concept link opens, by concept: the one anchored on that
    concept in this profile, preferring the same locale and then template.
    A concept without one is absent."""
    wanted = list(dict.fromkeys(entity_ids))
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT id, anchor_entity_id FROM generated_documents "
        "WHERE guideline_set = ? "
        f"AND anchor_entity_id IN ({', '.join('?' for _ in wanted)}) "
        "ORDER BY locale IS NOT ?, document_type != ?, document_type, id",
        (guideline_set, *wanted, locale, document_type),
    )
    found: dict[str, str] = {}
    for row in rows:
        found.setdefault(str(row["anchor_entity_id"]), str(row["id"]))
    return found


def move_anchors(
    conn: sqlite3.Connection, from_entity_id: str, into_entity_id: str
) -> int:
    """Re-anchor documents and in-flight runs on `from_entity_id` to
    `into_entity_id`, returning how many documents lost their anchor.

    Where the target already anchors a document of the same guideline set and
    type, the target's document keeps the identity and the source's document
    loses its anchor: it stays a slug-identified document, so no body is lost.
    A run in flight follows the same rule, so it writes under the anchor its
    entity has by then.
    """
    unanchored = conn.execute(
        "UPDATE generated_documents SET anchor_entity_id = NULL "
        "WHERE anchor_entity_id = ? AND EXISTS (SELECT 1 FROM generated_documents AS held "
        "WHERE held.anchor_entity_id = ? "
        "AND held.guideline_set = generated_documents.guideline_set "
        "AND held.document_type = generated_documents.document_type)",
        (from_entity_id, into_entity_id),
    ).rowcount
    conn.execute(
        "UPDATE generated_documents SET anchor_entity_id = ? WHERE anchor_entity_id = ?",
        (into_entity_id, from_entity_id),
    )
    conn.execute(
        "UPDATE documentation_runs SET anchor_entity_id = NULL "
        "WHERE finished_at IS NULL AND anchor_entity_id = ? "
        "AND EXISTS (SELECT 1 FROM generated_documents AS held "
        "WHERE held.anchor_entity_id = ? "
        "AND held.guideline_set = documentation_runs.guideline_set "
        "AND held.document_type = documentation_runs.document_type)",
        (from_entity_id, into_entity_id),
    )
    conn.execute(
        "UPDATE documentation_runs SET anchor_entity_id = ? "
        "WHERE finished_at IS NULL AND anchor_entity_id = ?",
        (into_entity_id, from_entity_id),
    )
    return unanchored


def clear_anchors(conn: sqlite3.Connection, entity_id: str) -> int:
    """Drop `entity_id` as an anchor from documents and in-flight runs,
    returning how many documents lost it. The documents stay slug-identified,
    keeping their bodies and history."""
    unanchored = conn.execute(
        "UPDATE generated_documents SET anchor_entity_id = NULL "
        "WHERE anchor_entity_id = ?",
        (entity_id,),
    ).rowcount
    conn.execute(
        "UPDATE documentation_runs SET anchor_entity_id = NULL "
        "WHERE finished_at IS NULL AND anchor_entity_id = ?",
        (entity_id,),
    )
    return unanchored


# A profile can change audience between the deployed revision and the head.
_DOCUMENTS = """
    SELECT d.*, current_rev.source_document_id, current_rev.source_revision,
           source.current_revision AS source_current_revision,
           json_extract(head.profile_snapshot, '$.audience') AS current_audience,
           json_extract(live.profile_snapshot, '$.audience') AS live_audience
    FROM generated_documents d
    LEFT JOIN generated_document_revisions current_rev
      ON current_rev.document_id = d.id AND current_rev.revision = d.current_revision
    LEFT JOIN generated_documents source ON source.id = current_rev.source_document_id
    LEFT JOIN documentation_runs head ON head.id = d.last_run_id
    LEFT JOIN generated_document_revisions r
      ON r.document_id = d.id AND r.revision = d.live_revision
    LEFT JOIN documentation_runs live ON live.id = r.run_id
"""


def get_document(conn: sqlite3.Connection, document_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        _DOCUMENTS + "WHERE d.id = ?", (document_id,)
    ).fetchone()
    return row


_HTTP_URL = TypeAdapter(HttpUrl)


def validate_publication(
    conn: sqlite3.Connection, document_id: str, url: str | None, revision: int | None
) -> None:
    if url is None and revision is None:
        return
    if url is None or revision is None:
        raise ValueError("Provide both url and revision, or null for both to withdraw")
    try:
        parsed = _HTTP_URL.validate_python(url, strict=True)
        if (
            "@" in urlsplit(url).netloc
            or not parsed.host
            or "" in parsed.host.removesuffix(".").split(".")
        ):
            raise ValueError
    except ValueError:
        raise ValueError(
            "Provide an absolute HTTP or HTTPS URL without credentials"
        ) from None
    if type(revision) is not int or not 1 <= revision < 2**63:
        raise ValueError("revision must be a positive integer")
    if get_revision(conn, document_id, revision) is None:
        raise ValueError("generated document revision not found")


def _set_publication(
    conn: sqlite3.Connection, row: sqlite3.Row, url: str | None, revision: int | None
) -> None:
    conn.execute(
        "UPDATE generated_documents SET live_url = ?, live_revision = ?, "
        "publication_version = publication_version + 1 WHERE id = ?",
        (url, revision, row["id"]),
    )
    if row["live_revision"] != revision:
        published_documents.reindex(conn, row["id"])


def record_release(
    conn: sqlite3.Connection, live: Mapping[str, tuple[str | None, int | None]]
) -> None:
    """Save what one website upload just put online or took down, all or nothing.

    The server made this upload, so it replaces earlier reports.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for document_id, (url, revision) in live.items():
            row = get_document(conn, document_id)
            if row is None or (row["live_url"], row["live_revision"]) == (
                url,
                revision,
            ):
                continue
            validate_publication(conn, document_id, url, revision)
            _set_publication(conn, row, url, revision)


def record_publication(
    conn: sqlite3.Connection,
    document_id: str,
    url: str | None,
    revision: int | None,
    expected_publication_version: int,
) -> dict[str, object]:
    """Accept an exact retry, but never let a delayed retry undo another report."""
    if (
        type(expected_publication_version) is not int
        or expected_publication_version < 0
    ):
        raise ValueError("expected_publication_version must be a non-negative integer")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = get_document(conn, document_id)
        if row is None:
            raise ValueError("generated document not found")
        validate_publication(conn, document_id, url, revision)
        if (row["live_url"], row["live_revision"]) != (url, revision):
            if row["publication_version"] != expected_publication_version:
                raise errors.Conflict(
                    "Publication changed. Check what is live before reporting again."
                )
            _set_publication(conn, row, url, revision)
            row = get_document(conn, document_id)
            assert row is not None
        return {
            "document_id": document_id,
            "current_revision": row["current_revision"],
            **_publication_metadata(row),
        }


def record_delivery(
    conn: sqlite3.Connection,
    document_id: str,
    *,
    destination: str,
    path: str,
    reference: str,
    content_revision: str,
    target: str,
    revision: int,
    binding: str,
    pull_request_number: int | None = None,
) -> None:
    """Record a completed delivery of one revision without accepting or
    rewriting content.

    A delivery always leaves its pull request open. A caller that does not report the number keeps the known one
    for the same review URL; for a new URL the number is unknown, not stale.
    """
    try:
        conn.execute("BEGIN IMMEDIATE", ())
        current = get_document(conn, document_id)
        if current is None:
            raise ValueError(f"generated document not found: {document_id}")
        if pull_request_number is None and reference == current["delivery_reference"]:
            pull_request_number = current["pull_request_number"]
        if get_revision(conn, document_id, revision) is None:
            raise ValueError("generated document revision not found")
        cursor = conn.execute(
            "UPDATE generated_documents SET delivery_destination = ?, "
            "delivery_path = ?, delivery_reference = ?, "
            "delivery_content_revision = ?, delivery_target = ?, published_revision = ?, delivery_binding = ?, "
            "pull_request_number = ?, "
            "pull_request_state = ?, pull_request_refreshed_at = ? "
            "WHERE id = ?",
            (
                destination,
                path,
                reference,
                content_revision,
                target,
                revision,
                binding,
                pull_request_number,
                None if pull_request_number is None else "open",
                None if pull_request_number is None else _now(),
                document_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"generated document not found: {document_id}")
        conn.execute(
            "INSERT INTO generated_document_deliveries "
            "(document_id, revision, destination, binding, target, path, reference, content_revision, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(document_id, revision) DO UPDATE SET "
            "destination = excluded.destination, binding = excluded.binding, "
            "target = excluded.target, path = excluded.path, "
            "reference = excluded.reference, content_revision = excluded.content_revision, created_at = excluded.created_at",
            (
                document_id,
                revision,
                destination,
                binding,
                target,
                path,
                reference,
                content_revision,
                _now(),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def record_pull_request_state(
    conn: sqlite3.Connection, document_id: str, number: int, state: str
) -> None:
    """Record what the destination reported, unless a newer delivery moved on."""
    if state not in PULL_REQUEST_STATES:
        raise ValueError(f"invalid pull request state: {state}")
    conn.execute(
        "UPDATE generated_documents SET pull_request_state = ?, "
        "pull_request_refreshed_at = ? WHERE id = ? AND pull_request_number = ?",
        (state, _now(), document_id, number),
    )
    conn.commit()


def list_documents(
    conn: sqlite3.Connection, limit: int | None = 100
) -> list[sqlite3.Row]:
    limit_clause = "" if limit is None else " LIMIT ?"
    parameters: tuple[int, ...] = () if limit is None else (limit,)
    return list(
        conn.execute(
            _DOCUMENTS + "ORDER BY d.updated_at DESC, d.id DESC" + limit_clause,
            parameters,
        ).fetchall()
    )


def _statement_ids(row: sqlite3.Row) -> list[str]:
    statement_ids: list[str] = json.loads(row["statement_ids"])
    return statement_ids


def _review(row: sqlite3.Row) -> dict[str, object]:
    review: dict[str, object] = json.loads(row["review"])
    return review


def serialize_document(row: sqlite3.Row) -> dict[str, object]:
    return {
        **_revision_metadata(row),
        "id": row["id"],
        "slug": row["slug"],
        "title": row["title"],
        "guideline_set": row["guideline_set"],
        "document_type": row["document_type"],
        "body": row["body"],
        "statement_ids": _statement_ids(row),
        "review": _review(row),
        "delivery_destination": row["delivery_destination"],
        "delivery_path": row["delivery_path"],
        "delivery_reference": row["delivery_reference"],
        "delivery_content_revision": row["delivery_content_revision"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_run_id": row["last_run_id"],
    }


def serialize_document_summary(row: sqlite3.Row) -> dict[str, object]:
    """Return the body-less listing shape.

    Generated documents can run to kilobytes, and a caller listing them wants
    to know what exists before fetching one body in full. Run ownership is
    omitted because it does not authorize a replacement; a caller that intends
    to replace a document fetches the body needed for its digest expectation.
    """
    return {
        "id": row["id"],
        "slug": row["slug"],
        "title": row["title"],
        "guideline_set": row["guideline_set"],
        "document_type": row["document_type"],
        **_revision_metadata(row),
        "chars": len(row["body"]),
        "statement_ids": _statement_ids(row),
        "review": _review(row),
        "delivery_destination": row["delivery_destination"],
        "delivery_path": row["delivery_path"],
        "delivery_reference": row["delivery_reference"],
        "delivery_content_revision": row["delivery_content_revision"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
