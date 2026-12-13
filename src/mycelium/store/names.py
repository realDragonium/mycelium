"""Names: first-class references linking entities to statements."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from . import kernel
from .entities import ensure_preferred_name
from .kernel import _now, _record, _row_dict

# --- names ------------------------------------------------------------------


def create_name(
    conn: sqlite3.Connection,
    text: str,
    entity_id: str,
    generated_from_name_id: str | None = None,
) -> str:
    """Create a name row. `generated_from_name_id` marks it as an
    auto-generated plural derived from another name (see
    `mycelium.plurals`); NULL means human-authored."""
    ensure_preferred_name(conn, entity_id, preserve_fallback=True)
    name_id = f"nam_{uuid.uuid4().hex}"
    conn.execute(
        "INSERT INTO names (id, text, entity_id, generated_from_name_id, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (name_id, text, entity_id, generated_from_name_id, _now(), kernel.get_actor()),
    )
    _record(
        conn,
        "create",
        "name",
        name_id,
        after=_row_dict(get_name_by_id(conn, name_id)),
    )
    ensure_preferred_name(conn, entity_id)
    return name_id


def get_generated_children(conn: sqlite3.Connection, name_id: str) -> list[sqlite3.Row]:
    """Names auto-generated from `name_id` (its regular plural). Used to
    keep generated plurals in lockstep with their source on delete/rename/
    move."""
    return conn.execute(
        "SELECT id, text, entity_id FROM names WHERE generated_from_name_id = ?",
        (name_id,),
    ).fetchall()


def get_name_by_text(conn: sqlite3.Connection, text: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT id, text, entity_id, generated_from_name_id, "
        "created_at, updated_at, created_by, updated_by "
        "FROM names WHERE text = ?",
        (text,),
    ).fetchone()
    return row


def get_name_by_id(conn: sqlite3.Connection, name_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT id, text, entity_id, generated_from_name_id, "
        "created_at, updated_at, created_by, updated_by "
        "FROM names WHERE id = ?",
        (name_id,),
    ).fetchone()
    return row


def get_names_by_entity(conn: sqlite3.Connection, entity_id: str) -> list[sqlite3.Row]:
    """List names with the preferred name first, then alphabetical aliases."""
    return conn.execute(
        "SELECT n.id, n.text FROM names n JOIN entities e ON e.id = n.entity_id "
        "WHERE n.entity_id = ? ORDER BY (n.id = e.preferred_name_id) DESC, n.text",
        (entity_id,),
    ).fetchall()


def delete_name_mentions(conn: sqlite3.Connection, name_id: str) -> int:
    """Remove a name's derived mention rows — its `statement_mentions`
    (count returned) and its `pending_mentions` review-queue rows — so the
    name can be deleted under FK enforcement."""
    removed = conn.execute(
        "DELETE FROM statement_mentions WHERE name_id = ?", (name_id,)
    ).rowcount
    conn.execute("DELETE FROM pending_mentions WHERE name_id = ?", (name_id,))
    return removed


def delete_name(conn: sqlite3.Connection, name_id: str) -> None:
    """Delete a single name row. The caller must have cleared its derived
    mention rows (`delete_name_mentions`) and any generated-plural
    self-reference pointing at it first."""
    row = get_name_by_id(conn, name_id)
    conn.execute("DELETE FROM names WHERE id = ?", (name_id,))
    if row is not None:
        ensure_preferred_name(conn, row["entity_id"])


def delete_names_clearing_generated_refs(
    conn: sqlite3.Connection, name_ids: list[str]
) -> None:
    """Delete a batch of names that may reference each other as generated
    plurals: NULL out `generated_from_name_id` across the whole set first
    (the self-reference is a RESTRICT FK), then drop the rows."""
    if not name_ids:
        return
    entity_ids = {
        row["entity_id"]
        for name_id in name_ids
        if (row := get_name_by_id(conn, name_id)) is not None
    }
    conn.executemany(
        "UPDATE names SET generated_from_name_id = NULL WHERE id = ?",
        [(nid,) for nid in name_ids],
    )
    conn.executemany("DELETE FROM names WHERE id = ?", [(nid,) for nid in name_ids])
    for entity_id in entity_ids:
        ensure_preferred_name(conn, entity_id)


def list_entities(
    conn: sqlite3.Connection,
    prefix: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Entities with their preferred name, falling back to alphabetical order. The optional case-
    insensitive prefix filter matches ANY name attached to the entity —
    an entity found via an alias is still listed under its primary
    name."""
    if prefix:
        rows = conn.execute(
            """
            SELECT e.id AS id, e.description AS description,
                   COALESCE(MAX(CASE WHEN n.id = e.preferred_name_id THEN n.text END), MIN(n.text)) AS primary_name
            FROM entities e
            LEFT JOIN names n ON n.entity_id = e.id
            WHERE EXISTS (
                SELECT 1 FROM names a
                WHERE a.entity_id = e.id AND a.text LIKE ? COLLATE NOCASE
            )
            GROUP BY e.id
            ORDER BY primary_name
            LIMIT ? OFFSET ?
            """,
            (prefix + "%", limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT e.id AS id, e.description AS description,
                   COALESCE(MAX(CASE WHEN n.id = e.preferred_name_id THEN n.text END), MIN(n.text)) AS primary_name
            FROM entities e
            LEFT JOIN names n ON n.entity_id = e.id
            GROUP BY e.id
            ORDER BY primary_name
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return rows


def find_names_containing(
    conn: sqlite3.Connection, query: str, limit: int
) -> list[sqlite3.Row]:
    """Names containing `query`, case-insensitively, in insertion order."""
    return conn.execute(
        "SELECT id, text, entity_id FROM names "
        "WHERE instr(lower(text), lower(?)) > 0 "
        "ORDER BY (text = ? COLLATE NOCASE) DESC, rowid LIMIT ?",
        (query, query, limit),
    ).fetchall()


def entity_names(conn: sqlite3.Connection, entity_ids: Sequence[str]) -> dict[str, str]:
    """Each existing entity's preferred name, falling back as `list_entities`
    does: its alphabetically first name, then its id."""
    found: dict[str, str] = {}
    unique = list(dict.fromkeys(entity_ids))
    for offset in range(0, len(unique), 500):
        chunk = unique[offset : offset + 500]
        placeholders = ", ".join("?" for _entity_id in chunk)
        rows = conn.execute(
            "SELECT e.id, COALESCE(MAX(CASE WHEN n.id = e.preferred_name_id "
            "THEN n.text END), MIN(n.text), e.id) AS name "
            "FROM entities e LEFT JOIN names n ON n.entity_id = e.id "
            f"WHERE e.id IN ({placeholders}) GROUP BY e.id",
            tuple(chunk),
        )
        found.update((str(row["id"]), str(row["name"])) for row in rows)
    return found


#: The statement-filter value selecting statements without a system: those
#: about the knowledge base's own product.
MAIN_SYSTEM = "main"


def _statement_filters(
    *, entity_id: str | None, kind: str | None, system: str | None
) -> tuple[str, str, list[Any]]:
    """The join and WHERE conditions (on alias `b`) restricting statements to
    those mentioning `entity_id`, of `kind`, and with `system`: an entity id,
    or `MAIN_SYSTEM` for none. Returns (join, conditions, args); `conditions`
    starts with AND when non-empty."""
    join = ""
    conditions = ""
    args: list[Any] = []
    if entity_id is not None:
        join = (
            " JOIN statement_mentions bm ON bm.statement_id = b.id"
            " JOIN names n ON n.id = bm.name_id"
        )
        conditions += " AND n.entity_id = ?"
        args.append(entity_id)
    if kind is not None:
        conditions += " AND b.kind = ?"
        args.append(kind)
    if system == MAIN_SYSTEM:
        conditions += " AND b.system_entity_id IS NULL"
    elif system is not None:
        conditions += " AND b.system_entity_id = ?"
        args.append(system)
    return join, conditions, args


def list_statements(
    conn: sqlite3.Connection,
    limit: int = 50,
    offset: int = 0,
    entity_id: str | None = None,
    kind: str | None = None,
    system: str | None = None,
) -> list[sqlite3.Row]:
    """Statements in insertion order (rowid ascending).

    When `entity_id` is given, restricts to statements mentioning any
    name attached to that entity. DISTINCT collapses statements that
    mention multiple aliases of the same entity to a single row. `kind`
    and `system` (an entity id, or `MAIN_SYSTEM`) restrict further.
    """
    join, conditions, args = _statement_filters(
        entity_id=entity_id, kind=kind, system=system
    )
    distinct = "DISTINCT " if join else ""
    return conn.execute(
        f"SELECT {distinct}b.id, b.kind, b.text, b.system_entity_id, b.rowid AS rid "
        f"FROM statements b{join} WHERE 1{conditions} "
        "ORDER BY rid LIMIT ? OFFSET ?",
        (*args, limit, offset),
    ).fetchall()


def count_entities(conn: sqlite3.Connection, prefix: str | None = None) -> int:
    """Entity count, under the same alias-aware prefix filter as
    `list_entities` so the pair drives pagination consistently."""
    if prefix:
        count: int = conn.execute(
            """
            SELECT COUNT(*) AS n FROM entities e
            WHERE EXISTS (
                SELECT 1 FROM names a
                WHERE a.entity_id = e.id AND a.text LIKE ? COLLATE NOCASE
            )
            """,
            (prefix + "%",),
        ).fetchone()["n"]
        return count
    count = conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
    return count


def _grep_match(case_sensitive: bool) -> tuple[str, Callable[[str], str]]:
    """Returns (sql_predicate_template, param_transform) for a literal
    substring match. Uses SQLite's `instr` so glob/regex chars in the
    query are matched literally without escape gymnastics. Case
    folding is via `lower(...)` on both sides."""
    if case_sensitive:
        return ("instr({col}, ?) > 0", lambda q: q)
    return ("instr(lower({col}), ?) > 0", lambda q: q.lower())


def grep_statements(
    conn: sqlite3.Connection,
    query: str,
    case_sensitive: bool = False,
    entity_id: str | None = None,
    kind: str | None = None,
    limit: int = 50,
    offset: int = 0,
    system: str | None = None,
) -> list[sqlite3.Row]:
    """Statements whose `text` contains `query` as a literal substring.
    Insertion order. Optional case sensitivity, entity, kind and system
    filters."""
    predicate, transform = _grep_match(case_sensitive)
    join, conditions, args = _statement_filters(
        entity_id=entity_id, kind=kind, system=system
    )
    distinct = "DISTINCT " if join else ""
    return conn.execute(
        f"SELECT {distinct}b.id, b.kind, b.text, b.system_entity_id, b.rowid AS rid "
        f"FROM statements b{join} "
        f"WHERE {predicate.format(col='b.text')}{conditions} "
        "ORDER BY rid LIMIT ? OFFSET ?",
        (transform(query), *args, limit, offset),
    ).fetchall()


def keyword_statement_candidates(
    conn: sqlite3.Connection,
    tokens: list[str],
    *,
    kind: str | None,
    required_entity_ids: set[str],
    system: str | None = None,
    limit: int = 500,
) -> list[sqlite3.Row]:
    """Return a bounded pool matching any token and all requested entities,
    of `kind` and `system` when given."""
    if not tokens:
        return []

    def escape_like(token: str) -> str:
        return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    token_clause = " OR ".join("lower(b.text) LIKE ? ESCAPE '\\'" for _token in tokens)
    args: list[Any] = [f"%{escape_like(token)}%" for token in tokens]
    filters = [f"({token_clause})"]
    _join, conditions, filter_args = _statement_filters(
        entity_id=None, kind=kind, system=system
    )
    if conditions:
        filters.append(conditions.removeprefix(" AND "))
        args.extend(filter_args)
    if required_entity_ids:
        placeholders = ", ".join("?" for _entity_id in required_entity_ids)
        filters.append(
            "(SELECT COUNT(DISTINCT n.entity_id) FROM statement_mentions sm "
            "JOIN names n ON n.id = sm.name_id "
            f"WHERE sm.statement_id = b.id AND n.entity_id IN ({placeholders})) = ?"
        )
        args.extend(sorted(required_entity_ids))
        args.append(len(required_entity_ids))
    args.append(limit)
    return conn.execute(
        "SELECT b.id, b.text, b.rowid AS rid FROM statements b WHERE "
        + " AND ".join(filters)
        + " ORDER BY b.rowid LIMIT ?",
        args,
    ).fetchall()


def grep_page(
    conn: sqlite3.Connection,
    query: str,
    *,
    case_sensitive: bool,
    entity_id: str | None,
    kind: str | None,
    system: str | None,
    aliases: bool,
    limit: int,
    offset: int,
) -> tuple[int, list[sqlite3.Row]]:
    """Page a single set of matches, with an exact id first even when it also matches text."""
    predicate, transform = _grep_match(case_sensitive)
    join, conditions, args = _statement_filters(
        entity_id=entity_id, kind=kind, system=system
    )
    match = transform(query)
    distinct = "DISTINCT" if join else ""
    mention = "0"
    params = [query.strip(), match]
    if aliases and entity_id is None:
        mention = f"""b.id IN (
            SELECT m.statement_id FROM statement_mentions m JOIN names n ON n.id=m.name_id
            WHERE n.entity_id IN (SELECT entity_id FROM names WHERE {predicate.format(col="text")})
        )"""
        params.append(match)
    rows = conn.execute(
        f"""
        WITH candidates AS (
            SELECT {distinct} b.id, b.rowid AS rid, b.id=? AS exact,
                {predicate.format(col="b.text")} AS literal, {mention} AS alias
            FROM statements b{join} WHERE 1{conditions}
        ), hits AS (
            SELECT * FROM candidates WHERE exact OR literal OR alias
        ), page AS (
            SELECT * FROM hits ORDER BY exact DESC, rid LIMIT ? OFFSET ?
        )
        SELECT total, b.id, b.kind, b.text, b.system_entity_id,
            CASE WHEN p.exact THEN 'id' WHEN p.literal AND p.alias THEN 'both'
                WHEN p.literal THEN 'text' ELSE 'mention' END AS matched_via
        FROM (SELECT count(*) AS total FROM hits)
        LEFT JOIN page p ON 1 LEFT JOIN statements b ON b.id=p.id
        ORDER BY p.exact DESC, p.rid
    """,
        (*params, *args, limit, offset),
    ).fetchall()
    return rows[0]["total"], rows if rows[0]["id"] is not None else []


def count_grep_statements(
    conn: sqlite3.Connection,
    query: str,
    case_sensitive: bool = False,
    entity_id: str | None = None,
    kind: str | None = None,
    system: str | None = None,
) -> int:
    predicate, transform = _grep_match(case_sensitive)
    join, conditions, args = _statement_filters(
        entity_id=entity_id, kind=kind, system=system
    )
    return int(
        conn.execute(
            f"SELECT COUNT(DISTINCT b.id) AS n FROM statements b{join} "
            f"WHERE {predicate.format(col='b.text')}{conditions}",
            (transform(query), *args),
        ).fetchone()["n"]
    )


def count_statements(
    conn: sqlite3.Connection,
    entity_id: str | None = None,
    kind: str | None = None,
    system: str | None = None,
) -> int:
    join, conditions, args = _statement_filters(
        entity_id=entity_id, kind=kind, system=system
    )
    return int(
        conn.execute(
            f"SELECT COUNT(DISTINCT b.id) AS n FROM statements b{join} "
            f"WHERE 1{conditions}",
            args,
        ).fetchone()["n"]
    )


def reassign_names(
    conn: sqlite3.Connection, from_entity_id: str, to_entity_id: str
) -> int:
    """Move every name from one entity to another. Returns rows affected."""
    ensure_preferred_name(conn, to_entity_id, preserve_fallback=True)
    conn.execute(
        "UPDATE entities SET preferred_name_id = NULL WHERE id = ?", (from_entity_id,)
    )
    affected = conn.execute(
        "SELECT id FROM names WHERE entity_id = ?", (from_entity_id,)
    ).fetchall()
    befores = {r["id"]: _row_dict(get_name_by_id(conn, r["id"])) for r in affected}
    cur = conn.execute(
        "UPDATE names SET entity_id = ?, updated_at = ?, updated_by = ? "
        "WHERE entity_id = ?",
        (to_entity_id, _now(), kernel.get_actor(), from_entity_id),
    )
    for nid, before in befores.items():
        _record(
            conn,
            "update",
            "name",
            nid,
            before=before,
            after=_row_dict(get_name_by_id(conn, nid)),
            context={"reason": "reassign_names", "from_entity_id": from_entity_id},
        )
    ensure_preferred_name(conn, to_entity_id)
    return cur.rowcount


def set_name_entity(conn: sqlite3.Connection, name_id: str, entity_id: str) -> None:
    ensure_preferred_name(conn, entity_id, preserve_fallback=True)
    before = _row_dict(get_name_by_id(conn, name_id))
    conn.execute(
        "UPDATE entities SET preferred_name_id = NULL WHERE preferred_name_id = ? AND id != ?",
        (name_id, entity_id),
    )
    conn.execute(
        "UPDATE names SET entity_id = ?, updated_at = ?, updated_by = ? WHERE id = ?",
        (entity_id, _now(), kernel.get_actor(), name_id),
    )
    _record(
        conn,
        "update",
        "name",
        name_id,
        before=before,
        after=_row_dict(get_name_by_id(conn, name_id)),
        context={"reason": "set_name_entity"},
    )

    ensure_preferred_name(conn, entity_id)
    if before is not None:
        ensure_preferred_name(conn, before["entity_id"])


def rename_name(conn: sqlite3.Connection, name_id: str, new_text: str) -> None:
    """Change a name's `text` in place without changing its id or its
    entity binding. Statements that mentioned this name
    keep pointing at the same name_id and start rendering under the new
    text.

    Raises ValueError if the name_id is unknown, or if the new text is
    already used by a different name (caller should use `merge_entities`
    or `move_name` to resolve such a clash before retrying)."""
    row = conn.execute(
        "SELECT entity_id, text FROM names WHERE id = ?", (name_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"name {name_id!r} does not exist")
    if row["text"] == new_text:
        return
    clash = conn.execute(
        "SELECT id, entity_id FROM names WHERE text = ?", (new_text,)
    ).fetchone()
    if clash is not None and clash["id"] != name_id:
        raise ValueError(
            f"name text {new_text!r} is already used by name {clash['id']!r} "
            f"on entity {clash['entity_id']!r}; "
            "use merge_entities or move_name to resolve"
        )
    before = _row_dict(get_name_by_id(conn, name_id))
    conn.execute(
        "UPDATE names SET text = ?, updated_at = ?, updated_by = ? WHERE id = ?",
        (new_text, _now(), kernel.get_actor(), name_id),
    )
    _record(
        conn,
        "update",
        "name",
        name_id,
        before=before,
        after=_row_dict(get_name_by_id(conn, name_id)),
        context={"reason": "rename_name"},
    )


def invalidate_name_decisions(
    conn: sqlite3.Connection,
    name_id: str,
    reason: str,
    *,
    clear_all_mentions: bool = False,
) -> None:
    for row in conn.execute(
        "SELECT * FROM pending_mentions WHERE name_id = ?", (name_id,)
    ).fetchall():
        _record(
            conn,
            "delete",
            "mention_decision",
            f"{row['statement_id']}|{name_id}",
            before=_row_dict(row),
            context={"reason": reason},
        )
    if clear_all_mentions:
        conn.execute("DELETE FROM statement_mentions WHERE name_id = ?", (name_id,))
    else:
        conn.execute(
            "DELETE FROM statement_mentions WHERE name_id = ? AND statement_id IN "
            "(SELECT statement_id FROM pending_mentions WHERE name_id = ? AND approved_at IS NOT NULL)",
            (name_id, name_id),
        )
    conn.execute("DELETE FROM pending_mentions WHERE name_id = ?", (name_id,))
