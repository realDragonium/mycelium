"""SQLite persistence for entities, names, statements, mentions, and links.

Each thread gets its own substrate connection (see the connection provider),
so a reader never sees another request's uncommitted writes. Writers are
serialized process-wide through `transaction()`, and the unit of work that
handles an external request owns the transaction (helpers never commit; see
the transaction-ownership section below).

Names are first-class: every entity reference flows through a name, and
statement_mentions records which name a statement used (not just which
entity). This preserves enough information to merge entities or split a
name off into its own entity later without losing provenance.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .. import request_timing, timestamps
from ..connections import ConnectionProvider
from ..when_expression import WhenExpression, is_leaf

# --- audit context ----------------------------------------------------------
#
# Every write stamps `created_at` / `updated_at` (ISO-8601 UTC) and, when an
# actor is set, `created_by` / `updated_by`. The server sets this from the
# request's principal at the start of each call and clears it at the end;
# until an actor is set it stays None and the *_by columns remain NULL.
#
# A ContextVar keeps this per-request: concurrent requests each carry their own
# principal, and the value is copied into the threadpool task that runs a sync
# handler (the same mechanism `auth.current_principal` relies on), so a write
# always stamps the actor of the request that issued it.

_actor: ContextVar[str | None] = ContextVar("substrate_actor", default=None)


def set_actor(actor: str | None) -> None:
    """Set the current actor for subsequent writes on this context. None clears it."""
    _actor.set(actor)


def get_actor() -> str | None:
    return _actor.get()


# --- transaction ownership ---------------------------------------------------
#
# One rule everywhere: helpers never commit — the code handling an external
# unit of work (an MCP tool call, an HTTP request, a worker drain pass) owns
# the transaction and wraps it in `transaction(conn)`. That makes each unit
# of work atomic (a failure rolls the whole thing back instead of leaving a
# half-applied cascade on the connection), and it makes commit timing visible
# at the call site instead of buried per-helper.
#
# The context manager also serializes writers process-wide. Each thread holds
# its OWN substrate connection (see the connection provider below), so a reader
# never sees another request's uncommitted rows — but concurrent writers must
# still not interleave at the SQLite level. One process-wide reentrant lock
# gives that: every write unit of work acquires it, so writers queue in Python
# (they never race down to a SQLITE_BUSY), while reads take no lock at all.
# Reentrant so a nested `transaction()` on the same thread joins the outer one;
# only the outermost block commits or rolls back.
#
# Depth is keyed by id(conn). Because the write lock serializes writers, only
# one thread ever mutates the map at a time, and a thread only nests on its
# own connection. Entries are never removed: a recycled id would only ever
# find a zero depth (transaction() always restores it on exit).
_write_lock = request_timing.TimedLock()
_txn_depth: dict[int, int] = {}


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Own the write transaction for one unit of work.

    Acquires the process-wide write lock, yields, and commits on success or
    rolls back on exception. Reentrant: an inner block on the same thread
    joins the outer transaction and the outermost block decides.
    """
    with _write_lock.held():
        depth = _txn_depth.get(id(conn), 0)
        _txn_depth[id(conn)] = depth + 1
        try:
            yield conn
        except BaseException:
            if depth == 0:
                with suppress(BaseException):
                    conn.rollback()
            raise
        else:
            if depth == 0:
                try:
                    conn.commit()
                except BaseException:
                    with suppress(BaseException):
                        conn.rollback()
                    raise
        finally:
            _txn_depth[id(conn)] = depth


def in_transaction(conn: sqlite3.Connection) -> bool:
    """Whether `conn` is nested, for replay-aware persistence wrappers."""
    return _txn_depth.get(id(conn), 0) > 0


@contextmanager
def write_lock() -> Iterator[None]:
    """Serialize index recovery without changing transaction state.

    The write lock also protects in-memory vector-index mutation. Recovery
    after a failed commit must hold it directly: opening a transaction on that
    connection could commit the changes the failed commit left pending.
    """
    with _write_lock.held():
        yield


def _now() -> str:
    """ISO-8601 UTC timestamp with millisecond precision and trailing Z.

    Alias for the canonical `timestamps.now()` that substrate modules call
    as the package-local `_now`."""
    return timestamps.now()


# --- history recording ------------------------------------------------------
#
# Every state-changing write records an event into the attached `history` DB
# (a separate file from the working DB). The recording happens at the
# store-helper boundary, not via SQL triggers, because triggers can't tell
# `merge_statements` apart from a plain UPDATE — but the store helpers
# carry intent (rename vs. set_entity vs. reassign). Both the data write
# and the history INSERT share one transaction, so an audit log cannot
# diverge from the working DB even if the process crashes between them.
#
# When no history DB is attached (`connect(..., history_path=None)`),
# `_record` is a no-op — tests that don't care can skip it for free.


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def _record(
    conn: sqlite3.Connection,
    op: str,
    target_kind: str,
    target_id: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    """Append one event to history.history_events. No-op when no history
    DB is attached. Called inside store-helper write paths after the
    main write but before commit, so both records land in the same
    transaction.

    `op` values: create / update / delete / link / unlink / attach / detach.
    `target_kind` mirrors the table (statement, entity, name,
    statement_link, entity_link).
    `target_id` is the row id (or composite "a|b|c" for join tables).
    """
    if not has_history(conn):
        return
    conn.execute(
        "INSERT INTO history.history_events "
        "(at, actor, op, target_kind, target_id, before_json, after_json, context_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _now(),
            _actor.get(),
            op,
            target_kind,
            target_id,
            json.dumps(before) if before is not None else None,
            json.dumps(after) if after is not None else None,
            json.dumps(context) if context is not None else None,
        ),
    )


GLOSSARY_TABLE_DDL: dict[str, str] = {
    "statement_kind_glossary": """CREATE TABLE IF NOT EXISTS statement_kind_glossary (
    kind        TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    when_to_use TEXT,
    created_at  TEXT,
    updated_at  TEXT,
    created_by  TEXT,
    updated_by  TEXT
);""",
    "statement_link_type_glossary": """CREATE TABLE IF NOT EXISTS statement_link_type_glossary (
    link_type   TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    created_at  TEXT,
    updated_at  TEXT,
    created_by  TEXT,
    updated_by  TEXT
);""",
    "entity_link_type_glossary": """CREATE TABLE IF NOT EXISTS entity_link_type_glossary (
    link_type   TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    created_at  TEXT,
    updated_at  TEXT,
    created_by  TEXT,
    updated_by  TEXT
);""",
}


SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS entities (
    id          TEXT PRIMARY KEY,
    description TEXT,
    preferred_name_id TEXT REFERENCES names(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED,
    created_at  TEXT,
    updated_at  TEXT,
    created_by  TEXT,
    updated_by  TEXT
);

-- `kind` discriminates by the shape of claim the text makes. The glossary
-- seeds and describes the vocabulary, but it stays open: the schema enforces
-- only that kind is non-null. Phrasing checks and link direction rules are
-- applied by the write path, not here.
--
-- `system_entity_id` names the app or platform the statement belongs to; NULL
-- is the knowledge base's own product. Its index is `STATEMENT_SYSTEM_INDEX`:
-- this script also runs on stores that predate the column.
CREATE TABLE IF NOT EXISTS statements (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    system_entity_id TEXT REFERENCES entities(id),
    created_at TEXT,
    updated_at TEXT,
    created_by TEXT,
    updated_by TEXT
);

-- Idempotency marker for reviewed draft replay. It commits in the same
-- transaction as substrate mutations; the separate drafts database can then
-- recover finalization without replaying those mutations.
CREATE TABLE IF NOT EXISTS reviewed_draft_applications (
    application_id TEXT PRIMARY KEY,
    draft_id       TEXT NOT NULL,
    review_id      TEXT NOT NULL,
    committed_at   TEXT NOT NULL,
    result_json    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS statement_vector_ids (
    statement_id TEXT PRIMARY KEY REFERENCES statements(id),
    vector_id   INTEGER NOT NULL UNIQUE
);

-- `generated_from_name_id` marks an auto-generated regular plural and
-- links it to the singular name it was derived from. NULL means a
-- human-authored name (canonical or alias). Generated plurals are
-- cleaned up / regenerated when their source name is deleted or renamed
-- in app code (no FK cascade — the self-reference can't express it
-- cleanly and we want explicit control). They are ordinary name rows in
-- every other respect, so the exact-match matcher treats them uniformly.
-- `text` is unique COLLATE NOCASE: "Checklist" and "checklist" are the
-- same name, so a case-variant lookup resolves to the existing entity
-- instead of minting a duplicate. Stored casing is preserved for
-- display; NOCASE folds ASCII only (the mention matcher's Unicode
-- casefold is wider, and such collisions surface as co-mentions).
CREATE TABLE IF NOT EXISTS names (
    id         TEXT PRIMARY KEY,
    text       TEXT NOT NULL COLLATE NOCASE UNIQUE,
    entity_id  TEXT NOT NULL REFERENCES entities(id),
    generated_from_name_id TEXT REFERENCES names(id),
    created_at TEXT,
    updated_at TEXT,
    created_by TEXT,
    updated_by TEXT
);

CREATE TABLE IF NOT EXISTS name_vector_ids (
    name_id   TEXT PRIMARY KEY REFERENCES names(id),
    vector_id INTEGER NOT NULL UNIQUE
);

-- statement_mentions are DERIVED, not asserted: the matcher in
-- `mycelium.mentions` scans a statement's text for entity names/aliases
-- and materializes one row per mentioned entity (the representative name
-- the matcher chose). No caller sets these directly. The reverse index
-- supports the dirty-queue worker, which on a name/entity change must find
-- every statement currently mentioning a given name to recompute it.
CREATE TABLE IF NOT EXISTS statement_mentions (
    statement_id TEXT NOT NULL REFERENCES statements(id),
    name_id     TEXT NOT NULL REFERENCES names(id),
    PRIMARY KEY (statement_id, name_id)
);
CREATE INDEX IF NOT EXISTS statement_mentions_name ON statement_mentions (name_id);
-- Without this, an entity-filtered mention lookup scans every
-- statement_mentions row and resolves each name by primary key; with it
-- the planner drives from the (much smaller) name side instead.
CREATE INDEX IF NOT EXISTS names_entity ON names (entity_id);

-- Statement-to-statement directed edges. The `when_hash` column is the
-- SHA-256 hex of the canonicalized when expression, or the literal
-- sentinel "NONE" for unconditional links — keeping the column NOT NULL
-- lets the UNIQUE constraint do its job (SQLite treats NULLs as distinct
-- under UNIQUE, which would otherwise allow duplicate unconditional
-- links between the same endpoints). The when expression itself lives
-- in `when_nodes`, one row per tree node; an unconditional link has zero
-- rows there.
CREATE TABLE IF NOT EXISTS statement_links (
    link_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    from_statement_id TEXT NOT NULL REFERENCES statements(id),
    to_statement_id   TEXT NOT NULL REFERENCES statements(id),
    link_type         TEXT NOT NULL,
    when_hash         TEXT NOT NULL,
    created_at        TEXT,
    created_by        TEXT,
    UNIQUE (from_statement_id, to_statement_id, link_type, when_hash)
);
CREATE INDEX IF NOT EXISTS statement_links_from_id
    ON statement_links (from_statement_id, link_id);
CREATE INDEX IF NOT EXISTS statement_links_to_id
    ON statement_links (to_statement_id, link_id);

-- Tree storage for `when` expressions. Each row is a node. Internal
-- nodes have `op` set ("and" | "or" | "not") and `statement_id` NULL.
-- Leaves have `statement_id` set and `op` NULL. The CHECK constraint
-- enforces exactly one of the two columns. The root of a link's tree
-- is the node with parent_id = NULL; other nodes nest under it via
-- parent_id. Deleting the owning statement link cascades to its tree.
-- ON DELETE RESTRICT on statement_id requires writers to rewrite or remove
-- conditions before deleting the statements they reference.
CREATE TABLE IF NOT EXISTS when_nodes (
    node_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id     INTEGER NOT NULL REFERENCES statement_links(link_id) ON DELETE CASCADE,
    parent_id   INTEGER REFERENCES when_nodes(node_id) ON DELETE CASCADE,
    op          TEXT,
    statement_id TEXT REFERENCES statements(id) ON DELETE RESTRICT,
    child_index INTEGER NOT NULL,
    CHECK ((op IS NULL) <> (statement_id IS NULL)),
    CHECK (op IS NULL OR op IN ('and', 'or', 'not'))
);
CREATE INDEX IF NOT EXISTS when_nodes_link_id     ON when_nodes (link_id);
CREATE INDEX IF NOT EXISTS when_nodes_statement_id ON when_nodes (statement_id);
CREATE INDEX IF NOT EXISTS when_nodes_statement_link
    ON when_nodes (statement_id, link_id);

-- Entity-to-entity directed edges with an open `link_type` vocabulary.
-- Use case: a parent corporation `contains` its subsidiaries; a product
-- is a `kind-of` something more abstract; two providers `replace` each
-- other; etc. Distinct from statement_links because the domain is
-- different — entities are the long-lived hubs, statements are the
-- atomic facts. Mentions still flow through names, not these edges.
CREATE TABLE IF NOT EXISTS entity_links (
    from_entity_id TEXT NOT NULL REFERENCES entities(id),
    to_entity_id   TEXT NOT NULL REFERENCES entities(id),
    link_type      TEXT NOT NULL,
    created_at     TEXT,
    created_by     TEXT,
    PRIMARY KEY (from_entity_id, to_entity_id, link_type)
);

-- Vocabulary glossaries — DB-backed catalogs that document the
-- meaning of each statement `kind`, statement-link `link_type`, and
-- entity-link `link_type` value in use. The MCP / HTTP read tools
-- (list_statement_kinds, list_link_types, list_entity_link_types)
-- read from these tables; the website provides a CRUD surface so
-- definitions can be updated without a redeploy. Each table is seeded
-- from its packaged defaults only when that table is created; after that,
-- the DB is authoritative and curator changes survive restarts.
"""
    + "\n".join(GLOSSARY_TABLE_DDL.values())
    + """

-- Link-type aliases are the phrasings that express each link type; the
-- substrate only ever stores the canonical `link_type`. The same alias may
-- legitimately belong to two types, so identity is the (link_type, alias)
-- pair. Alias text is stored casefolded, stripped, and with internal
-- whitespace collapsed. `provenance` and `score` are present from the start so
-- automatic alias absorption will not require a later schema migration.
CREATE TABLE IF NOT EXISTS link_type_aliases (
    link_type   TEXT NOT NULL,
    alias       TEXT NOT NULL,
    provenance  TEXT NOT NULL DEFAULT 'seed',
    score       REAL,
    -- 'forward' reads the edge off the alias left to right ("A contains B");
    -- 'reverse' aliases name the relation from the far side ("A is part of B").
    direction   TEXT NOT NULL DEFAULT 'forward',
    created_at  TEXT,
    created_by  TEXT,
    PRIMARY KEY (link_type, alias)
);

-- Note: authentication tables (users, mcp_tokens, invites,
-- oauth_clients, oauth_codes) live in a SEPARATE SQLite file managed
-- by `auth_store.py`. The split lets you swap the substrate DB
-- (entities, statements, knowledge) without affecting identity or
-- tokens. See `auth_store.AUTH_SCHEMA`.

-- Reports filed by callers (humans or agents) flagging something
-- they noticed needs attention in the substrate — a missing topic,
-- a contradiction, an unclear claim. Body is free-form text.
-- `draft_id` / `statement_id` / `document_id` name what the report came
-- from when the reporter knows it; applying a draft resolves the open
-- reports that name it. Rows from before v16 leave them NULL.
--
-- No status column: a row is "open" while both resolved_at and
-- dismissed_at are NULL; "resolved" once resolved_at is set;
-- "dismissed" once dismissed_at is set. The CHECK prevents marking a
-- row both resolved AND dismissed — the two are mutually exclusive
-- terminal states. `created_by` / `resolved_by` / `dismissed_by`
-- store principal ids (mirrors the same actor convention as the
-- substrate audit columns).
CREATE TABLE IF NOT EXISTS knowledge_gaps (
    id           TEXT PRIMARY KEY,
    text         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    created_by   TEXT,
    resolved_at  TEXT,
    resolved_by  TEXT,
    dismissed_at TEXT,
    dismissed_by TEXT,
    draft_id     TEXT,
    statement_id TEXT,
    document_id  TEXT,
    CHECK (resolved_at IS NULL OR dismissed_at IS NULL)
);

-- Entity pairs a curator judged "not a duplicate", so the duplicate audit
-- stops proposing them. One row per unordered pair: the CHECK keeps the ids
-- sorted. Merging or deleting either entity drops the judgement with it.
CREATE TABLE IF NOT EXISTS entity_duplicate_dismissals (
    a_entity_id  TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    b_entity_id  TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    dismissed_at TEXT NOT NULL,
    dismissed_by TEXT,
    PRIMARY KEY (a_entity_id, b_entity_id),
    CHECK (a_entity_id < b_entity_id)
);

-- Which documentation audiences may see a statement. One row per labelled
-- statement; no row means unlabelled, which only internal audiences see.
-- `audiences` is a JSON array of audience ids from the prompts database
-- (no foreign key across files; an id of a retired audience grants nothing).
-- An AI label is dropped when the statement's text changes; a curator label
-- stays until a curator clears it, and the AI never overwrites it. A text
-- change stamps `text_changed_at` on a curator label until it is decided again.
-- `pending` is a JSON array of external audiences the AI granted that could
-- not see the statement before; they grant nothing until a curator confirms.
-- `decisions` is a JSON object of the curator's confirmations and rejections
-- of AI grants, keyed by audience id.
-- `narrowed` records an edit's relabel that took the statement away from
-- audiences that saw it: from which label, which audiences, and why.
-- `kept_on_edit` marks confirmed external grants an edit's relabel kept in
-- force, with the text they were confirmed for, until a curator looks.
CREATE TABLE IF NOT EXISTS statement_audience_labels (
    statement_id    TEXT PRIMARY KEY REFERENCES statements(id) ON DELETE CASCADE,
    audiences       TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('ai', 'curator')),
    reason          TEXT NOT NULL,
    model           TEXT,
    cost_usd        REAL,
    labelled_at     TEXT NOT NULL,
    labelled_by     TEXT,
    text_changed_at TEXT,
    pending         TEXT,
    decisions       TEXT,
    narrowed        TEXT,
    kept_on_edit    TEXT
);

-- Statements waiting for the audience labelling worker. A new statement or a
-- text change enqueues in the same transaction; existing statements reach it
-- only through an explicit backfill, which is what spends money. A failed
-- batch backs off by `next_attempt_at`; past the attempt limit a row waits
-- for the next backfill. `previous` holds the AI label an edit dropped and
-- the text it judged (JSON), so the relabel starts from it.
-- `backfill` marks rows an admin's backfill queued, which the worker drains
-- even with automatic labelling off.
CREATE TABLE IF NOT EXISTS audience_label_queue (
    statement_id    TEXT PRIMARY KEY REFERENCES statements(id) ON DELETE CASCADE,
    enqueued_at     TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error      TEXT,
    previous        TEXT,
    backfill        INTEGER NOT NULL DEFAULT 0
);

-- The last time a statement or knowledge gap was looked at, by the connect
-- pass (`attempted_by` NULL, outcome `looked`) or an outside agent, and what
-- it saw: the item's text, and the statements weighed for it (a JSON array of
-- ids). Until one of those changes the item is not offered again, unless the
-- outcome was `skipped`. Not foreign-keyed: an item is a statement or a gap.
CREATE TABLE IF NOT EXISTS curation_attempts (
    item_id      TEXT PRIMARY KEY,
    text         TEXT NOT NULL,
    neighbours   TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    attempted_by TEXT,
    outcome      TEXT NOT NULL
        CHECK (outcome IN ('looked', 'proposed', 'no_link', 'skipped',
                           'answered', 'resolved', 'not_applicable')),
    reason       TEXT,
    draft_id     TEXT
);

-- Curation items an outside agent holds until `expires_at`, with the
-- statements it was offered as neighbours. An expired row is free again.
CREATE TABLE IF NOT EXISTS curation_claims (
    item_id    TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    neighbours TEXT NOT NULL,
    claimed_by TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- Automatic work that reached its saved retry limit. Inputs make the stop
-- obsolete when the underlying item changes.
CREATE TABLE IF NOT EXISTS automation_stops (
    kind       TEXT NOT NULL
               CHECK (kind IN ('audience_review', 'connect', 'gap_follow_up',
                               'draft_review', 'curation', 'mention', 'embedding')),
    item_id    TEXT NOT NULL,
    inputs     TEXT NOT NULL,
    failures   INTEGER NOT NULL,
    stopped    INTEGER NOT NULL DEFAULT 0,
    reason     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (kind, item_id)
);

-- Durable dirty-queue for asynchronous mention recompute. Statement
-- upsert derives mentions synchronously (hot path stays consistent); a
-- name/alias/entity change instead enqueues work here, drained by the
-- background worker in `mycelium.mention_worker` off the event loop. The
-- row commits in the SAME transaction as the change that dirtied it, so a
-- crash between the two can't lose the recompute. Exactly one of
-- `statement_id` / `scan_text` is set:
--   statement_id — recompute this one statement (its derivable names
--                  changed: a name it mentions moved entity, was deleted,
--                  or its representative shifted).
--   scan_text    — a new/renamed name text became matchable; the worker
--                  scans statement text for this token-sequence and
--                  recomputes every statement that now contains it.
-- `claimed_at` is stamped when the worker takes a row, so an interrupted
-- drain is visible and re-claimable on restart.
CREATE TABLE IF NOT EXISTS mention_recompute_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    statement_id TEXT REFERENCES statements(id),
    scan_text    TEXT,
    enqueued_at  TEXT NOT NULL,
    claimed_at   TEXT,
    CHECK ((statement_id IS NULL) <> (scan_text IS NULL))
);
CREATE INDEX IF NOT EXISTS mention_recompute_queue_open
    ON mention_recompute_queue (id) WHERE claimed_at IS NULL;

-- Historical mention decisions. New ambiguous occurrences are query-time
-- candidates, not review tasks. Still-matching approvals survive recompute.
CREATE TABLE IF NOT EXISTS pending_mentions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    statement_id TEXT NOT NULL REFERENCES statements(id),
    name_id      TEXT NOT NULL REFERENCES names(id),
    created_at   TEXT NOT NULL,
    approved_at  TEXT,
    approved_by  TEXT,
    rejected_at  TEXT,
    rejected_by  TEXT,
    UNIQUE (statement_id, name_id),
    CHECK (approved_at IS NULL OR rejected_at IS NULL)
);
CREATE INDEX IF NOT EXISTS pending_mentions_statement
    ON pending_mentions (statement_id);
-- name_id is deleted by the name/entity cascade paths (delete_name,
-- delete_entity, plural regeneration) and FK-checked on name delete, so
-- it needs its own index — same as statement_mentions_name.
CREATE INDEX IF NOT EXISTS pending_mentions_name
    ON pending_mentions (name_id);
"""
)


def connect(
    db_path: Path | str, history_path: Path | str | None = None
) -> sqlite3.Connection:
    """Open the main DB. When `history_path` is given, attach a second
    database file under the schema name `history`. Writes record audit
    events into `history.history_events` in the same transaction as the
    main write — both commit or both roll back.

    Passing `history_path=None` disables history recording entirely;
    used by tests that don't care, and by tools that only read.
    """
    conn = sqlite3.connect(
        str(db_path), check_same_thread=False, factory=request_timing.TimedConnection
    )
    conn.row_factory = sqlite3.Row
    # Enforce the REFERENCES clauses already declared in the schema.
    # This catches dangling-reference bugs at write time without
    # restricting the open vocabulary or single-writer posture.
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL + a busy timeout let the background mention-recompute worker
    # (its own connection on its own thread) write without colliding with
    # foreground tool-calls: readers never block the writer, and a writer
    # that finds the lock held waits rather than erroring. WAL also lets an
    # out-of-process replicator tail the -wal file. No-op on :memory: DBs.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    if history_path is not None:
        conn.execute("ATTACH DATABASE ? AS history", (str(history_path),))
    return conn


# --- substrate connection provider ------------------------------------------
#
# Each thread gets its OWN connection to the substrate file (see
# `ConnectionProvider`). On WAL every connection reads a consistent
# last-committed snapshot, so a reader on one thread never observes another
# request's in-flight (uncommitted) writes.
#
# The generic provider owns the thread-local bookkeeping; the substrate's only
# DB-specific piece is that it attaches a `history` DB, so its config is a
# (db_path, history_path) pair. The module-level wrappers below keep the
# substrate-named API (`configure_substrate`, `substrate_connection`, …) that
# call sites and tests already use.

_substrate = ConnectionProvider[tuple[str, str | None]](
    "substrate",
    lambda cfg: connect(cfg[0], history_path=cfg[1]),
)


def configure_substrate(
    db_path: Path | str, history_path: Path | str | None = None
) -> None:
    """Point the provider at a substrate file. Threads (re)open lazily."""
    _substrate.configure(
        (str(db_path), str(history_path) if history_path is not None else None)
    )


def use_substrate_connection(conn: sqlite3.Connection) -> None:
    """Pin `conn` as this thread's substrate connection, overriding the
    configured path. For :memory: DBs and unit tests."""
    _substrate.use(conn)


def reset_substrate() -> None:
    """Forget the configured path and this thread's cached/override
    connection. Used between tests for isolation."""
    _substrate.reset()


def substrate_connection() -> sqlite3.Connection:
    """The calling thread's substrate connection."""
    return _substrate.connection()


def has_history(conn: sqlite3.Connection) -> bool:
    """True when a history DB is attached to this connection."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row["name"] == "history":
            return True
    return False


# Schema for the attached history DB. Lives in the `history` schema so
# inserts read as `INSERT INTO history.history_events (...)`. Kept in a
# separate file so the audit log can be archived, truncated, or detached
# without touching the working DB.
HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS history.history_events (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at           TEXT NOT NULL,
    actor        TEXT,
    op           TEXT NOT NULL,
    target_kind  TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    before_json  TEXT,
    after_json   TEXT,
    context_json TEXT
);
CREATE INDEX IF NOT EXISTS history.history_target
    ON history_events (target_kind, target_id, event_id);
CREATE INDEX IF NOT EXISTS history.history_at
    ON history_events (at);
CREATE INDEX IF NOT EXISTS history.history_actor
    ON history_events (actor);
"""


#: Created after the migration runner rather than in `SCHEMA`, which runs
#: before the column exists on an older store.
STATEMENT_SYSTEM_INDEX = (
    "CREATE INDEX IF NOT EXISTS statements_system ON statements (system_entity_id)"
)


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the substrate's schema up to the latest version.

    First create and seed missing glossary tables atomically, then apply
    `SCHEMA` (CREATE TABLE IF NOT EXISTS, which fully creates a fresh DB but is
    a no-op on existing tables). Finally, run the versioned migration runner,
    which catches up legacy DBs and fast-forwards fresh ones. See
    `mycelium.migrations` for details."""
    from .. import migrations
    from . import glossary, link_type_aliases

    def absent_glossary_tables() -> frozenset[str]:
        return frozenset(
            table
            for table in GLOSSARY_TABLE_DDL
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            is None
        )

    migrations.require_rescued_entity_statement_links(conn)
    new_glossary_tables = absent_glossary_tables()
    if new_glossary_tables:
        # Close any pending implicit transaction, as executescript did here.
        conn.commit()
        # sqlite3's legacy mode autocommits bare DDL, so BEGIN IMMEDIATE makes
        # create + seed atomic and serializes concurrent first starts.
        conn.execute("BEGIN IMMEDIATE")
        try:
            # This recheck makes the gate authoritative: a racer that lost the
            # create race must not re-seed tables that now exist.
            new_glossary_tables = absent_glossary_tables()
            if new_glossary_tables:
                for table in new_glossary_tables:
                    conn.execute(GLOSSARY_TABLE_DDL[table])
                glossary.seed_glossaries(conn, new_glossary_tables)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    conn.executescript(SCHEMA)
    migrations.apply_migrations(conn)
    conn.execute(STATEMENT_SYSTEM_INDEX)
    if has_history(conn):
        conn.executescript(HISTORY_SCHEMA)
    link_type_aliases.seed_link_type_aliases(conn)
    conn.commit()


# --- links: when-tree round-trip helpers -----------------------------------


def _insert_when_tree(
    conn: sqlite3.Connection,
    link_id: int,
    expr: WhenExpression,
) -> int:
    """Insert every node of the (already-canonicalized) `expr` under
    `link_id`. Returns the root node_id. The caller is responsible for
    canonicalizing first; this function preserves whatever shape it
    receives."""
    return _insert_when_node(conn, link_id, None, 0, expr)


def _inserted_rowid(cur: sqlite3.Cursor) -> int:
    """The rowid an INSERT just wrote; sqlite3 types `lastrowid` as optional."""
    rowid = cur.lastrowid
    assert rowid is not None
    return rowid


def _insert_when_node(
    conn: sqlite3.Connection,
    link_id: int,
    parent_id: int | None,
    child_index: int,
    expr: WhenExpression,
) -> int:
    if is_leaf(expr):
        cur = conn.execute(
            "INSERT INTO when_nodes "
            "(link_id, parent_id, op, statement_id, child_index) "
            "VALUES (?, ?, NULL, ?, ?)",
            (link_id, parent_id, expr["statement_id"], child_index),
        )
        return _inserted_rowid(cur)
    cur = conn.execute(
        "INSERT INTO when_nodes "
        "(link_id, parent_id, op, statement_id, child_index) "
        "VALUES (?, ?, ?, NULL, ?)",
        (link_id, parent_id, expr["op"], child_index),
    )
    node_id = _inserted_rowid(cur)
    for i, child in enumerate(expr["of"]):
        _insert_when_node(conn, link_id, node_id, i, child)
    return node_id


def _load_when_tree(
    conn: sqlite3.Connection,
    link_id: int,
) -> WhenExpression | None:
    """Reconstruct the when-expression tree for `link_id`, or None if
    the link is unconditional (no when_nodes rows)."""
    rows = conn.execute(
        "SELECT node_id, parent_id, op, statement_id, child_index "
        "FROM when_nodes WHERE link_id = ?",
        (link_id,),
    ).fetchall()
    if not rows:
        return None

    children_by_parent: dict[int | None, list[sqlite3.Row]] = defaultdict(list)
    nodes_by_id: dict[int, sqlite3.Row] = {}
    for r in rows:
        nodes_by_id[r["node_id"]] = r
        children_by_parent[r["parent_id"]].append(r)
    for kids in children_by_parent.values():
        kids.sort(key=lambda r: r["child_index"])

    roots = children_by_parent.get(None, [])
    if len(roots) != 1:
        # Schema invariant: exactly one root per link. Don't crash on
        # corrupted data — return what we can interpret.
        return None
    return _build_when(roots[0]["node_id"], nodes_by_id, children_by_parent)


def _build_when(
    node_id: int,
    nodes_by_id: dict[int, sqlite3.Row],
    children_by_parent: dict[int | None, list[sqlite3.Row]],
) -> WhenExpression:
    n = nodes_by_id[node_id]
    if n["statement_id"] is not None:
        return {"statement_id": n["statement_id"]}
    return {
        "op": n["op"],
        "of": [
            _build_when(c["node_id"], nodes_by_id, children_by_parent)
            for c in children_by_parent.get(node_id, [])
        ],
    }
