"""Entity records: create, read, update, delete."""

from __future__ import annotations

import sqlite3
import uuid

from .. import mentions
from . import kernel
from .kernel import _now, _record, _row_dict
from .statement_mentions import enqueue_recompute_scan

# --- entities ---------------------------------------------------------------


def create_entity(conn: sqlite3.Connection, description: str | None) -> str:
    entity_id = f"ent_{uuid.uuid4().hex}"
    conn.execute(
        "INSERT INTO entities (id, description, created_at, created_by) "
        "VALUES (?, ?, ?, ?)",
        (entity_id, description, _now(), kernel.get_actor()),
    )
    _record(
        conn,
        "create",
        "entity",
        entity_id,
        after=_row_dict(get_entity_by_id(conn, entity_id)),
    )
    return entity_id


def get_entity_by_id(conn: sqlite3.Connection, entity_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT id, description, preferred_name_id, created_at, updated_at, created_by, updated_by "
        "FROM entities WHERE id = ?",
        (entity_id,),
    ).fetchone()
    return row


def update_entity_description(
    conn: sqlite3.Connection, entity_id: str, description: str | None
) -> None:
    before = _row_dict(get_entity_by_id(conn, entity_id))
    conn.execute(
        "UPDATE entities SET description = ?, updated_at = ?, updated_by = ? "
        "WHERE id = ?",
        (description, _now(), kernel.get_actor(), entity_id),
    )
    _record(
        conn,
        "update",
        "entity",
        entity_id,
        before=before,
        after=_row_dict(get_entity_by_id(conn, entity_id)),
    )


def delete_entity(conn: sqlite3.Connection, entity_id: str) -> None:
    """Caller is responsible for ensuring no names point at this entity."""
    before = _row_dict(get_entity_by_id(conn, entity_id))
    conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
    if before is not None:
        _record(conn, "delete", "entity", entity_id, before=before)


def _rematch_preferred(
    conn: sqlite3.Connection, old_name_id: str | None, new_name_id: str | None
) -> None:
    """Queue a mention recompute for the names whose matching a change of
    preferred name alters: a short name, or the plural generated from it, is
    a mention only while preferred."""
    if old_name_id == new_name_id:
        return
    for row in conn.execute(
        "SELECT text FROM names WHERE id IN (:old, :new) "
        "OR generated_from_name_id IN (:old, :new)",
        {"old": old_name_id, "new": new_name_id},
    ).fetchall():
        if mentions.is_suspect_name(row["text"]):
            enqueue_recompute_scan(conn, row["text"])


def set_preferred_name(conn: sqlite3.Connection, entity_id: str, name_id: str) -> None:
    row = conn.execute(
        "SELECT entity_id, generated_from_name_id FROM names WHERE id = ?", (name_id,)
    ).fetchone()
    if row is None or row["entity_id"] != entity_id or row["generated_from_name_id"]:
        raise ValueError("Choose an authored name belonging to this concept")
    before = _row_dict(get_entity_by_id(conn, entity_id))
    conn.execute(
        "UPDATE entities SET preferred_name_id = ?, updated_at = ?, updated_by = ? WHERE id = ?",
        (name_id, _now(), kernel.get_actor(), entity_id),
    )
    _rematch_preferred(conn, before["preferred_name_id"] if before else None, name_id)
    _record(
        conn,
        "update",
        "entity",
        entity_id,
        before=before,
        after=_row_dict(get_entity_by_id(conn, entity_id)),
    )


def ensure_preferred_name(
    conn: sqlite3.Connection, entity_id: str, *, preserve_fallback: bool = False
) -> None:
    entity = get_entity_by_id(conn, entity_id)
    if entity is None:
        return
    current = conn.execute(
        "SELECT id FROM names WHERE id = ? AND entity_id = ?",
        (entity["preferred_name_id"], entity_id),
    ).fetchone()
    if current is not None:
        return
    order = (
        "text COLLATE NOCASE, id"
        if preserve_fallback
        else "generated_from_name_id IS NOT NULL, text COLLATE NOCASE, id"
    )
    name = conn.execute(
        f"SELECT id FROM names WHERE entity_id = ? ORDER BY {order} LIMIT 1",
        (entity_id,),
    ).fetchone()
    selected = name["id"] if name else None
    if selected == entity["preferred_name_id"]:
        return
    conn.execute(
        "UPDATE entities SET preferred_name_id = ?, updated_at = ?, updated_by = ? WHERE id = ?",
        (selected, _now(), kernel.get_actor(), entity_id),
    )
    _rematch_preferred(conn, entity["preferred_name_id"], selected)
    _record(
        conn,
        "update",
        "entity",
        entity_id,
        before=_row_dict(entity),
        after=_row_dict(get_entity_by_id(conn, entity_id)),
    )


# --- duplicate dismissals ------------------------------------------------------


def dismiss_entity_duplicate(conn: sqlite3.Connection, a: str, b: str) -> None:
    """Remember that entities `a` and `b` are not duplicates. Idempotent."""
    first, second = sorted((a, b))
    conn.execute(
        "INSERT OR IGNORE INTO entity_duplicate_dismissals "
        "(a_entity_id, b_entity_id, dismissed_at, dismissed_by) VALUES (?, ?, ?, ?)",
        (first, second, _now(), kernel.get_actor()),
    )


def restore_entity_duplicate(conn: sqlite3.Connection, a: str, b: str) -> None:
    """Forget a dismissal so the pair can be proposed again. Idempotent."""
    first, second = sorted((a, b))
    conn.execute(
        "DELETE FROM entity_duplicate_dismissals "
        "WHERE a_entity_id = ? AND b_entity_id = ?",
        (first, second),
    )


def list_entity_duplicate_dismissals(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every dismissal, newest first."""
    return conn.execute(
        "SELECT a_entity_id, b_entity_id, dismissed_at, dismissed_by "
        "FROM entity_duplicate_dismissals "
        "ORDER BY dismissed_at DESC, a_entity_id, b_entity_id"
    ).fetchall()


def dismissed_entity_duplicates(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """Every dismissed pair, ids sorted."""
    return {
        (row["a_entity_id"], row["b_entity_id"])
        for row in conn.execute(
            "SELECT a_entity_id, b_entity_id FROM entity_duplicate_dismissals"
        )
    }
