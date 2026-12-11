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
an anchor entity; the guideline set, document type and anchor then identify the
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
tables. They are unqueried snapshots written and read as a whole, so
relationship tables would add schema and queries without serving a lookup.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid as _uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from . import agent_tasks, doc_plans, errors, timestamps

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
    model         TEXT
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
    last_run_id   TEXT
);
CREATE INDEX IF NOT EXISTS generated_documents_updated ON generated_documents (updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_identity
    ON generated_documents (guideline_set, document_type, slug);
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
    conn.executescript(GENERATED_DOCUMENTS_SCHEMA)
    _add_refused_draft_columns(conn)
    _add_matched_document_column(conn)
    _add_model_columns(conn)
    _add_generated_document_review(conn)
    _add_generated_document_delivery(conn)
    _rekey_generated_documents(conn)
    _add_document_revisions(conn)
    _add_document_lifecycle(conn)
    _add_cited_statements(conn)
    _add_links_and_flows(conn)
    _add_draft_links_and_flows(conn)
    _add_run_summary(conn)
    doc_plans.migrate(conn)
    agent_tasks.migrate(conn)
    from . import document_maintenance  # local import: it builds on this module

    document_maintenance.migrate(conn)
    _add_run_automation(conn)
    _add_run_restarts(conn)
    conn.commit()


def _add_run_restarts(conn: sqlite3.Connection) -> None:
    """How many server starts found the run started and unfinished."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    if "restarts" not in columns:
        conn.execute(
            "ALTER TABLE documentation_runs "
            "ADD COLUMN restarts INTEGER NOT NULL DEFAULT 0"
        )


def _add_run_automation(conn: sqlite3.Connection) -> None:
    """What the maintenance sweep decided about a finished run: whether it
    was retried (and which run it retries) and whether it was published.
    Runs finished before this are marked decided, so turning on automatic
    retry or delivery acts only on runs that finish afterwards; an automatic
    revision still waiting for its publication keeps waiting."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    if "recovery" in columns:
        return
    for name, definition in (
        ("retry_of", "TEXT"),
        ("attempt", "INTEGER NOT NULL DEFAULT 0"),
        ("recovery", "TEXT CHECK (recovery IN ('none', 'retried', 'gave_up'))"),
        ("recovery_note", "TEXT"),
        (
            "delivery",
            "TEXT CHECK (delivery IN ('none', 'publishing', 'published', 'failed'))",
        ),
        ("delivery_error", "TEXT"),
        ("delivery_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ):
        conn.execute(f"ALTER TABLE documentation_runs ADD COLUMN {name} {definition}")
    conn.execute(
        "UPDATE documentation_runs SET recovery = 'none', delivery = 'none' "
        "WHERE finished_at IS NOT NULL AND id NOT IN (SELECT run_id FROM "
        "document_maintenance WHERE run_id IS NOT NULL AND delivery IS NULL)"
    )
    conn.execute(
        "UPDATE documentation_runs SET recovery = 'none' "
        "WHERE finished_at IS NOT NULL AND recovery IS NULL"
    )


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


class RevisionConflict(errors.Conflict):
    """The selected internal version is no longer the document head."""


PULL_REQUEST_STATES = ("open", "merged", "closed")


def _add_document_lifecycle(conn: sqlite3.Connection) -> None:
    """Add anchor identity and pull request tracking; every column is nullable.

    A document delivered before this reads its PR number back from the review
    URL, which delivery validated as `.../pull/<number>`; its state stays
    unknown until the next read refreshes it.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(generated_documents)")
    }
    backfill_numbers = "pull_request_number" not in columns
    for name, definition in (
        ("anchor_entity_id", "TEXT"),
        ("pull_request_number", "INTEGER"),
        (
            "pull_request_state",
            "TEXT CHECK (pull_request_state IN ('open', 'merged', 'closed'))",
        ),
        ("pull_request_refreshed_at", "TEXT"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE generated_documents ADD COLUMN {name} {definition}"
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_anchor "
        "ON generated_documents (guideline_set, document_type, anchor_entity_id) "
        "WHERE anchor_entity_id IS NOT NULL"
    )
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    for name, definition in (
        ("anchor_entity_id", "TEXT"),
        ("revision_base", "TEXT CHECK (revision_base IN ('internal', 'destination'))"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE documentation_runs ADD COLUMN {name} {definition}"
            )
    if not backfill_numbers:
        return
    for row in conn.execute(
        "SELECT id, delivery_reference FROM generated_documents "
        "WHERE delivery_reference IS NOT NULL"
    ).fetchall():
        match = re.search(r"/pull/([0-9]+)\Z", str(row["delivery_reference"]))
        if match:
            conn.execute(
                "UPDATE generated_documents SET pull_request_number = ? WHERE id = ?",
                (int(match.group(1)), row["id"]),
            )


def _add_cited_statements(conn: sqlite3.Connection) -> None:
    """Keep the text each revision's citations had when it was reviewed.

    NULL for a revision saved before this: nothing recorded what its
    statements said, so whether they changed since is unknown, not "no".
    """
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(generated_document_revisions)")
    }
    if "cited_statements" not in columns:
        conn.execute(
            "ALTER TABLE generated_document_revisions ADD COLUMN cited_statements TEXT"
        )


def _add_links_and_flows(conn: sqlite3.Connection) -> None:
    """Keep what each revision's body refers to beside it: the concept its
    links matched and the flows it places, as drawn when it was submitted.

    NULL for a revision saved before this, whose body has neither.
    """
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(generated_document_revisions)")
    }
    for name in ("concept_links", "flows"):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE generated_document_revisions ADD COLUMN {name} TEXT"
            )


def _add_draft_links_and_flows(conn: sqlite3.Connection) -> None:
    """Keep what a run's draft body refers to beside it, as a revision does:
    what the writer of a refused draft submitted.

    NULL for a run without a draft, and for a draft kept before this.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    for name in ("draft_concept_links", "draft_flows"):
        if name not in columns:
            conn.execute(f"ALTER TABLE documentation_runs ADD COLUMN {name} TEXT")


def _add_run_summary(conn: sqlite3.Connection) -> None:
    """What each run spent and gathered. NULL for a run recorded before this,
    and for one that never reached its first model turn."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    if "summary" not in columns:
        conn.execute("ALTER TABLE documentation_runs ADD COLUMN summary TEXT")


def _add_document_revisions(conn: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(generated_documents)")
    }
    for name, definition in (
        ("current_revision", "INTEGER NOT NULL DEFAULT 1"),
        ("published_revision", "INTEGER"),
        ("delivery_binding", "TEXT"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE generated_documents ADD COLUMN {name} {definition}"
            )
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    for name, definition in (
        ("target_document_id", "TEXT"),
        ("target_revision", "INTEGER"),
        ("result_revision", "INTEGER"),
        ("profile_revisions", "TEXT NOT NULL DEFAULT '{}'"),
        ("profile_snapshot", "TEXT NOT NULL DEFAULT '{}'"),
        ("review_notes", "TEXT"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE documentation_runs ADD COLUMN {name} {definition}"
            )
    conn.executescript(DOCUMENT_REVISIONS_SCHEMA)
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
    backfill_delivery_receipts(conn)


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


def list_revisions(conn: sqlite3.Connection, document_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM generated_document_revisions WHERE document_id = ? ORDER BY revision DESC",
            (document_id,),
        )
    )


def get_revision(
    conn: sqlite3.Connection, document_id: str, revision: int
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM generated_document_revisions WHERE document_id = ? AND revision = ?",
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


def _revision_metadata(row: sqlite3.Row) -> dict[str, object]:
    number = row["pull_request_number"]
    return {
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


def _add_refused_draft_columns(conn: sqlite3.Connection) -> None:
    """Add the refused-draft columns to a DB created before they existed.

    The schema script only runs CREATE TABLE IF NOT EXISTS, so an existing
    drafts DB keeps its old column set. Runs finished before the upgrade read
    as having no draft, which is what they are: their text was discarded and
    cannot be recovered.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    for column in ("draft_title", "draft_body"):
        if column not in columns:
            conn.execute(f"ALTER TABLE documentation_runs ADD COLUMN {column} TEXT")


def _add_matched_document_column(conn: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    if "matched_document_id" not in columns:
        conn.execute(
            "ALTER TABLE documentation_runs ADD COLUMN matched_document_id TEXT"
        )


def _add_model_columns(conn: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(documentation_runs)")
    }
    for column in ("provider", "model", "reasoning_effort"):
        if column not in columns:
            conn.execute(f"ALTER TABLE documentation_runs ADD COLUMN {column} TEXT")


def _add_generated_document_review(conn: sqlite3.Connection) -> None:
    """Add `generated_documents.review` to a DB created before it existed.

    The schema script only runs CREATE TABLE IF NOT EXISTS, so an existing
    drafts DB keeps its old column set and every later document write would
    fail despite the column appearing in the script.

    Rows written before the upgrade read as `{}`: no review record was kept
    for that page. This is deliberately not represented as a passing review.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(generated_documents)")
    }
    if "review" not in columns:
        conn.execute(
            "ALTER TABLE generated_documents "
            "ADD COLUMN review TEXT NOT NULL DEFAULT '{}'"
        )


def _add_generated_document_delivery(conn: sqlite3.Connection) -> None:
    """Add delivery fields to a DB created before delivery was available.

    Rows written before the upgrade read as null in every field: the document
    has no recorded destination. Each column is added independently so startup
    remains idempotent after an interrupted schema migration.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(generated_documents)")
    }
    delivery_columns = (
        "delivery_destination",
        "delivery_target",
        "delivery_path",
        "delivery_reference",
        "delivery_content_revision",
        "revision_source_content_revision",
    )
    for column in delivery_columns:
        if column not in columns:
            conn.execute(f"ALTER TABLE generated_documents ADD COLUMN {column} TEXT")


def _rekey_generated_documents(conn: sqlite3.Connection) -> None:
    """Replace the old slug-only key with the document's full identity.

    SQLite cannot remove the table-level UNIQUE constraint or make the two
    identity columns non-null in place, so deployed tables need rebuilding.
    The copy cannot encounter a duplicate under the new key: a triple is a
    strictly finer identity than slug alone, and every legacy slug was unique.
    """
    slug_only_unique = False
    for index in conn.execute("PRAGMA index_list(generated_documents)"):
        if index["unique"] != 1 or index["origin"] != "u":
            continue
        index_name = '"' + index["name"].replace('"', '""') + '"'
        columns = [
            row["name"] for row in conn.execute(f"PRAGMA index_info({index_name})")
        ]
        if columns == ["slug"]:
            slug_only_unique = True
            break

    # Matching only SQLite's table-constraint origin makes this idempotent:
    # the replacement identity index is explicitly created and has origin 'c'.
    if not slug_only_unique:
        return

    # sqlite3's legacy isolation level lets DDL autocommit unless a transaction
    # is opened explicitly; losing the old table halfway through is not safe.
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE generated_documents_rekeyed (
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
                last_run_id   TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO generated_documents_rekeyed
                (id, slug, title, guideline_set, document_type, body,
                statement_ids, review, delivery_destination, delivery_target, delivery_path,
                delivery_reference, delivery_content_revision, created_at,
                revision_source_content_revision, updated_at, last_run_id)
            SELECT id, slug, title, COALESCE(guideline_set, ''),
                   COALESCE(document_type, ''), body, statement_ids, review,
                   delivery_destination, delivery_target, delivery_path, delivery_reference,
                   delivery_content_revision, created_at,
                   revision_source_content_revision, updated_at, last_run_id
            FROM generated_documents
            """
        )
        conn.execute("DROP TABLE generated_documents")
        conn.execute(
            "ALTER TABLE generated_documents_rekeyed RENAME TO generated_documents"
        )
        conn.execute(
            "CREATE INDEX generated_documents_updated "
            "ON generated_documents (updated_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX generated_documents_identity "
            "ON generated_documents (guideline_set, document_type, slug)"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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
    anchor_entity_id: str | None = None,
    review_notes: Sequence[Mapping[str, object]] = (),
    retry_of: str | None = None,
    attempt: int = 0,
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
            "(id, prompt, guideline_set, document_type, created_at, created_by, provider, model, reasoning_effort, target_document_id, target_revision, anchor_entity_id, review_notes, retry_of, attempt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            ),
        )
    return run_id


def follow_retry(conn: sqlite3.Connection, run_id: str, retry_id: str) -> None:
    """Point what followed a run that wrote nothing, its plan item or its
    automatic revision, at the run retrying it."""
    with conn:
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
        "UPDATE documentation_runs SET summary = ? WHERE id = ? AND finished_at IS NULL",
        (json.dumps(summary), run_id),
    )
    conn.commit()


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
    result_revision: int | None = None,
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
        "matched_document_id = ?, result_revision = COALESCE(?, result_revision), "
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
            result_revision,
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


def list_runs(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            _RUN_COLUMNS + "FROM documentation_runs AS r "
            "LEFT JOIN generated_documents AS d ON d.id = r.document_id "
            "ORDER BY r.created_at DESC, r.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    )


def count_active(conn: sqlite3.Connection) -> int:
    """Runs that have started and not finished. The executor's concurrency
    bound is counted from here rather than from live threads, so a restart
    that loses the threads does not also lose the count."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM documentation_runs "
        "WHERE started_at IS NOT NULL AND finished_at IS NULL"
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

    An anchor creates a new document under its own identity. Its title may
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
    if guideline_set is None:
        guideline_set = ""
    if document_type is None:
        document_type = ""

    # sqlite3's legacy isolation level leaves the read outside a transaction
    # unless one is opened explicitly; another writer must not interleave here.
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT id, body, statement_ids, review, last_run_id, current_revision "
            "FROM generated_documents "
            "WHERE guideline_set = ? AND document_type = ? AND slug = ?",
            (guideline_set, document_type, slug),
        ).fetchone()
        if expected_revision is not None:
            if updates is None:
                raise ValueError(
                    "expected_revision requires an explicit document target"
                )
            require_revision(conn, updates, expected_revision)
        if anchor_entity_id is not None:
            if updates is not None:
                raise ValueError("an anchor identifies a new document only")
            if run_id is not None:
                anchor_entity_id = _run_anchor(conn, run_id, anchor_entity_id)
            if anchor_entity_id is not None:
                _refuse_second_anchor(
                    conn, guideline_set, document_type, anchor_entity_id
                )
            slug = _free_slug(conn, guideline_set, document_type, slug)
            existing = None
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
                "created_at, updated_at, last_run_id, anchor_entity_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            "UPDATE generated_documents SET current_revision = ? WHERE id = ?",
            (revision, document_id),
        )
        conn.execute(
            "INSERT INTO generated_document_revisions "
            "(document_id, revision, parent_revision, slug, title, guideline_set, document_type, body, "
            "statement_ids, review, created_at, run_id, cited_statements, "
            "concept_links, flows) "
            "SELECT id, current_revision, ?, slug, title, guideline_set, document_type, body, "
            "statement_ids, review, updated_at, last_run_id, ?, ?, ? "
            "FROM generated_documents WHERE id = ?",
            (
                revision - 1 if revision > 1 else None,
                None
                if cited_statements is None
                else json.dumps(dict(cited_statements)),
                links_json,
                flows_json,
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


def _refuse_second_anchor(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    anchor_entity_id: str,
) -> None:
    anchored = find_by_anchor(conn, guideline_set, document_type, anchor_entity_id)
    if anchored is not None:
        raise ValueError(
            f"document write refused: document {anchored['id']!r} already holds "
            f"anchor {anchor_entity_id!r} for ({guideline_set!r}, "
            f"{document_type!r}); revise that document instead"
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


def find_by_anchor(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    anchor_entity_id: str,
) -> sqlite3.Row | None:
    """The document a request with this identity should revise, if any."""
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM generated_documents WHERE guideline_set = ? "
        "AND document_type = ? AND anchor_entity_id = ?",
        (guideline_set, document_type, anchor_entity_id),
    ).fetchone()
    return row


def linked_documents(
    conn: sqlite3.Connection,
    guideline_set: str,
    document_type: str,
    entity_ids: Sequence[str],
) -> dict[str, str]:
    """The document a concept link opens, by concept: the one anchored on that
    concept in this profile, of this template when there is one and otherwise
    of the template that comes first by name. A concept without one is absent."""
    wanted = list(dict.fromkeys(entity_ids))
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT id, anchor_entity_id FROM generated_documents "
        "WHERE guideline_set = ? "
        f"AND anchor_entity_id IN ({', '.join('?' for _ in wanted)}) "
        "ORDER BY document_type != ?, document_type, id",
        (guideline_set, *wanted, document_type),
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


def get_document(conn: sqlite3.Connection, document_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM generated_documents WHERE id = ?", (document_id,)
    ).fetchone()
    return row


def record_delivery(
    conn: sqlite3.Connection,
    document_id: str,
    *,
    destination: str,
    path: str,
    reference: str,
    content_revision: str,
    expected_body_digest: str | None = None,
    target: str | None = None,
    revision: int | None = None,
    binding: str | None = None,
    pull_request_number: int | None = None,
) -> None:
    """Record a completed delivery without accepting or rewriting content.

    Legacy omissions retain a known revision only for the same delivered content
    and location. A credential binding may carry forward only at the same target;
    missing metadata never authorizes a changed publication destination.

    A delivery always leaves its pull request open. A caller that does not report the number keeps the known one
    for the same review URL; for a new URL the number is unknown, not stale.
    """
    try:
        conn.execute("BEGIN IMMEDIATE", ())
        current = get_document(conn, document_id)
        if current is None:
            raise ValueError(f"generated document not found: {document_id}")
        if expected_body_digest is not None and revision is None:
            if body_digest(str(current["body"])) != expected_body_digest:
                raise ValueError(
                    "document changed while delivery was in progress; retry delivery"
                )
        same_target = (
            destination == current["delivery_destination"]
            and target is not None
            and current["delivery_target"] is not None
            and json.loads(target) == json.loads(current["delivery_target"])
        )
        if binding is None and same_target:
            binding = current["delivery_binding"]
        if pull_request_number is None and reference == current["delivery_reference"]:
            pull_request_number = current["pull_request_number"]
        if (
            revision is None
            and same_target
            and path == current["delivery_path"]
            and content_revision == current["delivery_content_revision"]
        ):
            revision = current["published_revision"]
        if revision is not None:
            if get_revision(conn, document_id, revision) is None:
                raise ValueError("generated document revision not found")
            target = target if target is not None else "{}"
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
        if revision is not None:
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
                    target or "{}",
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
            "SELECT * FROM generated_documents "
            "ORDER BY updated_at DESC, id DESC" + limit_clause,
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
