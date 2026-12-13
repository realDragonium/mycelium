"""UI-shaped read models: substrate dump, counts and activity feed."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, TypedDict

from .kernel import _load_when_tree

# --- read models (UI-shaped) ------------------------------------------------
# Pure reads that assemble the exact JSON shapes the bundled web UI expects.
# They live here (not in the HTTP layer) so the endpoints stay thin translators
# and all substrate SQL stays behind the store boundary. No commits.


def _like_escape(s: str) -> str:
    """Escape LIKE wildcards so a substring `query` matches literally.

    `%` and `_` are LIKE metacharacters and `\\` is our chosen ESCAPE char;
    all three must be backslash-escaped. Callers pair this with an
    `ESCAPE '\\'` clause on the LIKE.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


GraphData = dict[str, list[dict[str, object]]]


def substrate_dump(conn: sqlite3.Connection) -> GraphData:
    """All records and links in the shape used by the bundled UI."""
    return _graph_data(conn, None, None)


def dump_neighbourhood(
    conn: sqlite3.Connection, focus: str, *, detail: bool = False
) -> GraphData | None:
    """One hop in either direction, plus every entity the selected statements mention."""
    if conn.execute("SELECT 1 FROM entities WHERE id = ?", (focus,)).fetchone():
        statement_ids = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT m.statement_id FROM names n "
                "JOIN statement_mentions m ON m.name_id = n.id WHERE n.entity_id = ?",
                (focus,),
            )
        ]
        if detail:
            statement_ids.extend(
                row[0]
                for row in conn.execute(
                    "SELECT id FROM statements WHERE system_entity_id = ?", (focus,)
                )
            )
        entity_ids = {focus}
        for row in conn.execute(
            "SELECT to_entity_id FROM entity_links WHERE from_entity_id = ? "
            "UNION ALL SELECT from_entity_id FROM entity_links WHERE to_entity_id = ?",
            (focus, focus),
        ):
            entity_ids.add(row[0])
    else:
        statement_ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM statements WHERE id = :focus "
                "UNION SELECT to_statement_id FROM statement_links WHERE from_statement_id = :focus "
                "UNION SELECT from_statement_id FROM statement_links WHERE to_statement_id = :focus",
                {"focus": focus},
            )
        ]
        if not statement_ids:
            return None
        entity_ids = set()
        if detail:
            # The detail page shows six levels of lineage, conditions on the
            # displayed edges and the edges this statement itself gates.
            statement_ids.extend(
                row[0]
                for row in conn.execute(
                    """
                WITH RECURSIVE ancestors(id, depth) AS (
                    SELECT :focus, 0
                    UNION
                    SELECT l.from_statement_id, a.depth + 1 FROM ancestors a
                    JOIN statement_links l ON l.to_statement_id = a.id
                    WHERE l.link_type = 'contains' AND a.depth < 6
                ), gated AS (
                    SELECT from_statement_id, to_statement_id FROM statement_links
                    JOIN when_nodes USING(link_id) WHERE statement_id = :focus
                )
                SELECT id FROM ancestors
                UNION SELECT from_statement_id FROM gated
                UNION SELECT to_statement_id FROM gated
                UNION SELECT w.statement_id FROM statement_links l JOIN when_nodes w USING(link_id)
                    WHERE (l.from_statement_id = :focus OR l.to_statement_id = :focus)
                      AND w.statement_id IS NOT NULL
                """,
                    {"focus": focus},
                )
            )
    if detail:
        entity_ids.update(
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT system_entity_id FROM statements WHERE system_entity_id IS NOT NULL "
                "AND id IN (SELECT value FROM json_each(?))",
                (json.dumps(statement_ids),),
            )
        )
    return _graph_data(conn, statement_ids, entity_ids)


def review_graph(
    conn: sqlite3.Connection, statements: set[str], entities: set[str]
) -> GraphData:
    """Load both endpoints of each link incident on a draft target."""
    ids = json.dumps(sorted(statements))
    statements.update(
        row[0]
        for row in conn.execute(
            """SELECT to_statement_id FROM statement_links WHERE from_statement_id IN (SELECT value FROM json_each(:ids))
           UNION SELECT from_statement_id FROM statement_links WHERE to_statement_id IN (SELECT value FROM json_each(:ids))""",
            {"ids": ids},
        )
    )
    entities.update(
        row[0]
        for row in conn.execute(
            """SELECT to_entity_id FROM entity_links WHERE from_entity_id IN (SELECT value FROM json_each(:ids))
           UNION SELECT from_entity_id FROM entity_links WHERE to_entity_id IN (SELECT value FROM json_each(:ids))
           UNION SELECT system_entity_id FROM statements WHERE system_entity_id IS NOT NULL
              AND id IN (SELECT value FROM json_each(:statements))""",
            {"ids": json.dumps(sorted(entities)), "statements": ids},
        )
    )
    return _graph_data(conn, sorted(statements), entities)


def _graph_data(
    conn: sqlite3.Connection,
    statement_ids: list[str] | None,
    entity_ids: set[str] | None,
) -> GraphData:
    def rows(
        query: str,
        ids: str | None,
        key: str,
        *,
        order: str = "rowid",
        target: str | None = None,
    ) -> sqlite3.Cursor:
        if ids is None:
            return conn.execute(query)
        query += f" WHERE {key} IN (SELECT value FROM json_each(:ids))"
        if target:
            # Probe the index by source only. Probing both ends costs one lookup per pair.
            query += f" AND +{target} IN (SELECT value FROM json_each(:ids))"
        return conn.execute(f"{query} ORDER BY {order}", {"ids": ids})

    statements_json = json.dumps(statement_ids) if statement_ids is not None else None
    mentions: dict[str, list[str]] = {}
    # Keep mention order independent of whether SQLite considers names cheaper to scan.
    for r in rows(
        "SELECT m.statement_id, n.entity_id FROM statement_mentions m "
        "CROSS JOIN names n ON n.id = m.name_id",
        statements_json,
        "m.statement_id",
        order="m.rowid",
    ):
        mentions.setdefault(r["statement_id"], []).append(r["entity_id"])
        if entity_ids is not None:
            entity_ids.add(r["entity_id"])

    statements: list[dict[str, object]] = [
        {
            "id": r["id"],
            "kind": r["kind"],
            "text": r["text"],
            "system": r["system_entity_id"],
            "mentions": list(dict.fromkeys(mentions.get(r["id"], []))),
        }
        for r in rows(
            "SELECT id, kind, text, system_entity_id FROM statements",
            statements_json,
            "id",
        )
    ]
    entities_json = json.dumps(list(entity_ids)) if entity_ids is not None else None
    names: list[dict[str, object]] = []
    primary: dict[str, str] = {}
    for r in rows("SELECT id, text, entity_id FROM names", entities_json, "entity_id"):
        eid = r["entity_id"]
        names.append({"id": r["id"], "text": r["text"], "entity": eid})
        primary[eid] = min(primary.get(eid, r["text"]), r["text"])

    entities: list[dict[str, object]] = [
        {
            "id": r["id"],
            "name": r["preferred"]
            if r["preferred"] is not None
            else primary.get(r["id"], r["id"]),
            "description": r["description"] or "",
        }
        for r in rows(
            "SELECT e.id, e.description, n.text AS preferred FROM entities e "
            "LEFT JOIN names n ON n.id = e.preferred_name_id AND n.entity_id = e.id",
            entities_json,
            "e.id",
            order="e.rowid",
        )
    ]
    links: list[dict[str, object]] = []
    for r in rows(
        "SELECT link_id, from_statement_id, to_statement_id, link_type, when_hash "
        "FROM statement_links",
        statements_json,
        "from_statement_id",
        target="to_statement_id",
        order="from_statement_id, to_statement_id, link_type, when_hash",
    ):
        entry: dict[str, object] = {
            "from": r["from_statement_id"],
            "to": r["to_statement_id"],
            "link_type": r["link_type"],
        }
        if r["when_hash"] != "NONE":
            tree = _load_when_tree(conn, r["link_id"])
            if tree is not None:
                entry["when"] = tree
        links.append(entry)

    entity_links: list[dict[str, object]] = [
        {
            "from": r["from_entity_id"],
            "to": r["to_entity_id"],
            "link_type": r["link_type"],
        }
        for r in rows(
            "SELECT from_entity_id, to_entity_id, link_type FROM entity_links",
            entities_json,
            "from_entity_id",
            target="to_entity_id",
            order="from_entity_id, to_entity_id, link_type",
        )
    ]
    return {
        "entities": entities,
        "names": names,
        "statements": statements,
        "links": links,
        "entity_links": entity_links,
    }


class ConceptDegree(TypedDict):
    id: str
    name: str
    statements: int
    links: int


def concept_degrees(conn: sqlite3.Connection) -> list[ConceptDegree]:
    """Count each mentioning statement once, even when it uses several aliases."""
    rows = conn.execute("""
        WITH endpoints AS (
            SELECT from_entity_id AS entity_id FROM entity_links
            UNION ALL
            SELECT to_entity_id FROM entity_links
        ), links AS (
            SELECT entity_id, COUNT(*) AS degree FROM endpoints GROUP BY entity_id
        )
        SELECT e.id, COALESCE(MAX(CASE WHEN n.id = e.preferred_name_id THEN n.text END),
                               MIN(n.text), e.id) AS name,
               COUNT(DISTINCT m.statement_id) AS statements, COALESCE(links.degree, 0) AS links
        FROM entities e
        LEFT JOIN names n ON n.entity_id = e.id
        LEFT JOIN statement_mentions m ON m.name_id = n.id
        LEFT JOIN links ON links.entity_id = e.id
        GROUP BY e.id
    """)
    degrees = [
        ConceptDegree(
            id=r["id"], name=r["name"], statements=r["statements"], links=r["links"]
        )
        for r in rows
    ]
    degrees.sort(key=lambda d: (-d["statements"], -d["links"], d["name"].lower()))
    return degrees


class SubstrateCounts(TypedDict):
    statements: int
    entities: int
    names: int
    links: int
    entity_links: int


def substrate_counts(conn: sqlite3.Connection) -> SubstrateCounts:
    """How many of each record `substrate_dump` would return."""
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM statements), (SELECT COUNT(*) FROM entities), "
        "(SELECT COUNT(*) FROM names), (SELECT COUNT(*) FROM statement_links), "
        "(SELECT COUNT(*) FROM entity_links)"
    ).fetchone()
    statements, entities, names, links, entity_links = (int(n) for n in row)
    return SubstrateCounts(
        statements=statements,
        entities=entities,
        names=names,
        links=links,
        entity_links=entity_links,
    )


# The activity feed unions every table's create/update/link timestamps into a
# single event stream. Sourced from the live `created_at`/`updated_at` columns
# — not the attached history log — so deletes are invisible (the row is gone).
_ACTIVITY_UNION = """
    SELECT created_at AS at, 'create' AS op, 'entity' AS target_kind,
           id AS target_id, created_by AS actor
      FROM entities WHERE created_at IS NOT NULL
    UNION ALL
    SELECT updated_at, 'update', 'entity', id, updated_by
      FROM entities
     WHERE updated_at IS NOT NULL AND updated_at <> COALESCE(created_at, '')
    UNION ALL
    SELECT created_at, 'create', 'statement', id, created_by
      FROM statements WHERE created_at IS NOT NULL
    UNION ALL
    SELECT updated_at, 'update', 'statement', id, updated_by
      FROM statements
     WHERE updated_at IS NOT NULL AND updated_at <> COALESCE(created_at, '')
    UNION ALL
    SELECT created_at, 'create', 'name', id, created_by
      FROM names WHERE created_at IS NOT NULL
    UNION ALL
    SELECT updated_at, 'update', 'name', id, updated_by
      FROM names
     WHERE updated_at IS NOT NULL AND updated_at <> COALESCE(created_at, '')
    UNION ALL
    SELECT created_at, 'link', 'statement_link',
           from_statement_id || '|' || to_statement_id || '|' || link_type,
           created_by
      FROM statement_links WHERE created_at IS NOT NULL
    UNION ALL
    SELECT created_at, 'link', 'entity_link',
           from_entity_id || '|' || to_entity_id || '|' || link_type,
           created_by
      FROM entity_links WHERE created_at IS NOT NULL
"""


def activity_feed(
    conn: sqlite3.Connection,
    *,
    limit: int,
    offset: int,
    ops: set[str],
    kinds: set[str],
    query: str,
) -> tuple[list[sqlite3.Row], int]:
    """Page over recent creates/updates/links, newest first.

    Filters are already-validated clean args: `ops`/`kinds` are subsets of
    the feed's op/target_kind vocabularies, and `query` is a stripped
    case-insensitive substring match on target_id (empty string = no
    filter). `limit`/`offset` are assumed pre-clamped by the caller.

    Returns `(rows, total)` where each row carries `at`, `op`,
    `target_kind`, `target_id`, `actor`, and `total` is the unpaged match
    count.
    """
    where_parts: list[str] = []
    params: list[Any] = []
    if ops:
        where_parts.append(f"op IN ({','.join('?' for _ in ops)})")
        params.extend(sorted(ops))
    if kinds:
        where_parts.append(f"target_kind IN ({','.join('?' for _ in kinds)})")
        params.extend(sorted(kinds))
    if query:
        where_parts.append(r"LOWER(target_id) LIKE ? ESCAPE '\'")
        params.append(f"%{_like_escape(query.lower())}%")
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    base = f"SELECT * FROM ({_ACTIVITY_UNION}){where_sql}"

    total_row = conn.execute(f"SELECT COUNT(*) AS n FROM ({base})", params).fetchone()
    total = int(total_row["n"]) if total_row else 0

    rows = conn.execute(
        f"{base} ORDER BY at DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return rows, total


def history_feed(
    conn: sqlite3.Connection,
    *,
    limit: int,
    offset: int,
    ops: set[str],
    kinds: set[str],
    query: str,
) -> tuple[list[sqlite3.Row], int]:
    """Page over the attached transactional audit log, newest first.

    Unlike `activity_feed` (which reconstructs events from the live tables'
    `created_at`/`updated_at` and therefore cannot show deletes or a
    superseded update), this reads `history.history_events` — the durable
    record written in the same transaction as every state-changing write.
    Deletes, unlinks, and every historical update are all present.

    Requires a history DB to be attached (`has_history(conn)`); the caller
    is responsible for falling back to `activity_feed` when it isn't.

    Filters mirror `activity_feed`: `ops`/`kinds` are already-validated
    subsets, `query` is a stripped case-insensitive substring match on
    `target_id`, and `limit`/`offset` are pre-clamped. Ordering is by the
    monotonic `event_id` so equal timestamps keep a stable order.

    Returns `(rows, total)` where each row carries `event_id`, `at`, `op`,
    `target_kind`, `target_id`, `actor`, `before_json`, and `after_json`.
    """
    where_parts: list[str] = []
    params: list[Any] = []
    if ops:
        where_parts.append(f"op IN ({','.join('?' for _ in ops)})")
        params.extend(sorted(ops))
    if kinds:
        where_parts.append(f"target_kind IN ({','.join('?' for _ in kinds)})")
        params.extend(sorted(kinds))
    if query:
        where_parts.append(r"LOWER(target_id) LIKE ? ESCAPE '\'")
        params.append(f"%{_like_escape(query.lower())}%")
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    total_row = conn.execute(
        f"SELECT COUNT(*) AS n FROM history.history_events{where_sql}", params
    ).fetchone()
    total = int(total_row["n"]) if total_row else 0

    rows = conn.execute(
        "SELECT event_id, at, actor, op, target_kind, target_id, "
        "before_json, after_json, context_json "
        f"FROM history.history_events{where_sql} "
        "ORDER BY event_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return rows, total
