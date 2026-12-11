"""Derived matches, recomputation, and historical mention decisions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from .. import mentions as mention_index
from .kernel import _now
from .statements import list_all_names

# --- mentions ---------------------------------------------------------------


def replace_mentions(
    conn: sqlite3.Connection, statement_id: str, name_ids: list[str]
) -> None:
    conn.execute(
        "DELETE FROM statement_mentions WHERE statement_id = ?", (statement_id,)
    )
    conn.executemany(
        "INSERT OR IGNORE INTO statement_mentions (statement_id, name_id) VALUES (?, ?)",
        [(statement_id, nid) for nid in name_ids],
    )


def get_mentions(conn: sqlite3.Connection, statement_id: str) -> list[sqlite3.Row]:
    """Returns rows with name_id, name (text), and entity_id."""
    return conn.execute(
        "SELECT n.id AS name_id, n.text AS name, n.entity_id "
        "FROM statement_mentions bm "
        "JOIN names n ON n.id = bm.name_id "
        "WHERE bm.statement_id = ?",
        (statement_id,),
    ).fetchall()


def add_mentions(
    conn: sqlite3.Connection, statement_id: str, name_ids: list[str]
) -> int:
    """Append mentions idempotently. Returns rows actually inserted —
    pre-existing (statement_id, name_id) pairs are silently skipped."""
    if not name_ids:
        return 0
    cur = conn.executemany(
        "INSERT OR IGNORE INTO statement_mentions (statement_id, name_id) VALUES (?, ?)",
        [(statement_id, nid) for nid in name_ids],
    )
    return cur.rowcount


def remove_mentions(
    conn: sqlite3.Connection, statement_id: str, name_ids: list[str]
) -> int:
    """Remove the listed mention rows. Missing rows are silently skipped.
    Returns rows actually deleted."""
    if not name_ids:
        return 0
    placeholders = ",".join("?" * len(name_ids))
    cur = conn.execute(
        f"DELETE FROM statement_mentions "
        f"WHERE statement_id = ? AND name_id IN ({placeholders})",
        [statement_id, *name_ids],
    )
    return cur.rowcount


# --- derived mentions -------------------------------------------------------
#
# Mentions are not asserted; they are derived from statement text by the
# pure matcher in `mycelium.mentions`. The functions below are the only
# writers of `statement_mentions` in normal
# operation — the sync statement-upsert path, the async recompute worker,
# and the one-shot backfill all funnel through `derive_mentions`.


def build_name_index(
    conn: sqlite3.Connection,
) -> dict[str, list[mention_index.IndexedName]]:
    """Compile every name/alias into a matcher index. Built once per
    statement-write, per worker drain, or per backfill — never cached on
    the connection, so it always reflects the latest names."""
    rows = list_all_names(conn)
    preferred = {
        r[0]
        for r in conn.execute(
            "SELECT preferred_name_id FROM entities WHERE preferred_name_id IS NOT NULL"
        )
    }
    preferred |= {r["id"] for r in rows if r["generated_from_name_id"] in preferred}
    return mention_index.build_index(
        ((r["id"], r["entity_id"], r["text"]) for r in rows), preferred=preferred
    )


def _retain_legacy_approvals(
    conn: sqlite3.Connection, statement_id: str, keep_name_ids: list[str]
) -> None:
    keep = set(keep_name_ids)
    for row in conn.execute(
        "SELECT name_id FROM pending_mentions WHERE statement_id = ? "
        "AND approved_at IS NOT NULL",
        (statement_id,),
    ).fetchall():
        if row["name_id"] not in keep:
            conn.execute(
                "DELETE FROM pending_mentions WHERE statement_id = ? AND name_id = ?",
                (statement_id, row["name_id"]),
            )


def derive_mentions(
    conn: sqlite3.Connection,
    statement_id: str,
    text: str,
    index: dict[str, list[mention_index.IndexedName]],
) -> mention_index.MatchResult:
    """Recompute distinctive matches and still-matching historical approvals.

    Ambiguous matches remain query-time discovery candidates. No new review
    tasks are created; the legacy table only preserves existing decisions.
    """
    result = mention_index.match_text(text, index)
    auto_ids = [m.name_id for m in result.mentions]
    suspect_ids = [s.name_id for s in result.suspects]
    approved = {
        r["name_id"]
        for r in conn.execute(
            "SELECT name_id FROM pending_mentions "
            "WHERE statement_id = ? AND approved_at IS NOT NULL",
            (statement_id,),
        ).fetchall()
    }
    keep_approved = [nid for nid in suspect_ids if nid in approved]
    replace_mentions(conn, statement_id, auto_ids + keep_approved)
    # An approved name that now matches by itself keeps its approval while the
    # text still holds it: it may be ambiguous again after a change of
    # preferred name.
    rest = sorted(approved - set(keep_approved))
    still_named = [
        r["id"]
        for r in conn.execute(
            f"SELECT id, text FROM names WHERE id IN ({','.join('?' * len(rest))})",
            rest,
        )
        if mention_index.text_contains_name(text, r["text"])
    ]
    _retain_legacy_approvals(conn, statement_id, keep_approved + still_named)
    return result


def clear_derived_for_statement(conn: sqlite3.Connection, statement_id: str) -> int:
    """Remove a statement's derived rows so the statement can be deleted:
    its `statement_mentions`, its `pending_mentions`, and any queued
    recompute jobs (all FK statements(id) under RESTRICT). Returns the
    number of mention rows removed."""
    removed = conn.execute(
        "DELETE FROM statement_mentions WHERE statement_id = ?", (statement_id,)
    ).rowcount
    conn.execute("DELETE FROM pending_mentions WHERE statement_id = ?", (statement_id,))
    conn.execute(
        "DELETE FROM mention_recompute_queue WHERE statement_id = ?", (statement_id,)
    )
    return removed


def statements_mentioning_name(conn: sqlite3.Connection, name_id: str) -> list[str]:
    """All statement ids that currently mention `name_id` (via the reverse
    index). Used to find recompute targets when a name's binding changes."""
    return [
        r["statement_id"]
        for r in conn.execute(
            "SELECT statement_id FROM statement_mentions WHERE name_id = ?",
            (name_id,),
        ).fetchall()
    ]


def statements_sharing_entities(
    conn: sqlite3.Connection, entity_ids: Iterable[str]
) -> list[tuple[str, str]]:
    """Return statement and entity pairs for materialized shared mentions."""
    unique_ids = list(dict.fromkeys(entity_ids))
    pairs: list[tuple[str, str]] = []
    # Keep each query below SQLite's host-parameter limit.
    for start in range(0, len(unique_ids), 500):
        chunk = unique_ids[start : start + 500]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT DISTINCT sm.statement_id, n.entity_id "
            "FROM statement_mentions sm "
            "JOIN names n ON n.id = sm.name_id "
            f"WHERE n.entity_id IN ({placeholders})",
            chunk,
        ).fetchall()
        pairs.extend((row["statement_id"], row["entity_id"]) for row in rows)
    return pairs


def all_statement_ids(conn: sqlite3.Connection) -> list[str]:
    return [r["id"] for r in conn.execute("SELECT id FROM statements").fetchall()]


def all_statements_with_text(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """(id, text) for every statement. Used by the recompute worker's scan
    pass and by the backfill."""
    return conn.execute("SELECT id, text FROM statements").fetchall()


# --- mention recompute queue (drained by mention_worker) --------------------


def enqueue_recompute_statements(
    conn: sqlite3.Connection, statement_ids: Iterable[str]
) -> None:
    """Mark statements dirty: their derivable mentions may have changed
    because a name they reference moved, was deleted, or its representative
    shifted. Idempotent in effect — duplicate rows just recompute twice."""
    rows = [(sid, _now()) for sid in dict.fromkeys(statement_ids)]
    if rows:
        conn.executemany(
            "INSERT INTO mention_recompute_queue (statement_id, enqueued_at) "
            "VALUES (?, ?)",
            rows,
        )


def enqueue_recompute_scan(conn: sqlite3.Connection, scan_text: str) -> None:
    """Mark that a new/renamed name text became matchable; the worker scans
    statement text for this token-sequence and recomputes every statement
    that now contains it."""
    conn.execute(
        "INSERT INTO mention_recompute_queue (scan_text, enqueued_at) VALUES (?, ?)",
        (scan_text, _now()),
    )


def claim_recompute_batch(
    conn: sqlite3.Connection, limit: int, skip: Iterable[int] = ()
) -> list[sqlite3.Row]:
    """Claim up to `limit` unclaimed queue rows (stamp claimed_at) and
    return them, passing over `skip` and rows stopped at their retry limit.
    Claiming and reading happen in one transaction so two workers (or a
    restart mid-drain) can't double-process — though there is only ever one
    worker."""
    rows = conn.execute(
        "SELECT id, statement_id, scan_text FROM mention_recompute_queue "
        "WHERE claimed_at IS NULL "
        "AND id NOT IN (SELECT value FROM json_each(?)) "
        "AND CAST(id AS TEXT) NOT IN (SELECT item_id FROM automation_stops "
        "WHERE kind = 'mention' AND stopped = 1) "
        "ORDER BY id LIMIT ?",
        (json.dumps(list(skip)), limit),
    ).fetchall()
    if rows:
        now = _now()
        conn.executemany(
            "UPDATE mention_recompute_queue SET claimed_at = ? WHERE id = ?",
            [(now, r["id"]) for r in rows],
        )
    return rows


def delete_recompute_rows(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    ids = list(ids)
    if ids:
        conn.executemany(
            "DELETE FROM mention_recompute_queue WHERE id = ?",
            [(i,) for i in ids],
        )


def reset_claimed_recompute(conn: sqlite3.Connection) -> None:
    """Un-claim every claimed-but-undeleted row. Run once on worker startup
    so a drain interrupted by a crash/restart is retried rather than
    stranded."""
    conn.execute(
        "UPDATE mention_recompute_queue SET claimed_at = NULL WHERE claimed_at IS NOT NULL"
    )


def count_open_recompute(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM mention_recompute_queue WHERE claimed_at IS NULL"
        ).fetchone()[0]
    )
