from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable

from . import survey


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold()))


def migrate(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'published_terms'"
        ).fetchone():
            return
        conn.execute(
            "CREATE TABLE published_terms (term TEXT NOT NULL, document_id TEXT NOT NULL, "
            "in_title INTEGER NOT NULL, PRIMARY KEY (term, document_id))"
        )
        conn.execute("CREATE INDEX terms_by_document ON published_terms(document_id)")
        conn.execute(
            "CREATE TABLE published_citations (statement_id TEXT NOT NULL, "
            "document_id TEXT NOT NULL, PRIMARY KEY (statement_id, document_id))"
        )
        conn.execute(
            "CREATE INDEX citations_by_document ON published_citations(document_id)"
        )
        reindex(conn)


def reindex(conn: sqlite3.Connection, document_id: str | None = None) -> None:
    target = "" if document_id is None else " WHERE document_id = ?"
    params = () if document_id is None else (document_id,)
    conn.execute("DELETE FROM published_terms" + target, params)
    conn.execute("DELETE FROM published_citations" + target, params)
    live = (
        "SELECT r.document_id, r.title, r.body, r.statement_ids "
        "FROM generated_documents d JOIN generated_document_revisions r "
        "ON r.document_id = d.id AND r.revision = d.live_revision "
        "WHERE d.live_url IS NOT NULL"
    )
    if document_id is not None:
        live += " AND d.id = ?"
    for key, title, body, ids in conn.execute(live, params):
        heading = _terms(title)
        conn.executemany(
            "INSERT INTO published_terms(term, document_id, in_title) VALUES (?, ?, ?)",
            ((word, key, word in heading) for word in sorted(heading | _terms(body))),
        )
        conn.executemany(
            "INSERT INTO published_citations(statement_id, document_id) VALUES (?, ?)",
            ((sid, key) for sid in set(json.loads(ids))),
        )


_LIVE = """
    SELECT d.id, d.group_id, d.live_url, d.current_revision, r.revision, r.title, r.locale,
           r.source_revision IS NOT source.current_revision AS translation_outdated,
           json_extract(run.profile_snapshot, '$.audience.id') AS audience_id,
           json_extract(run.profile_snapshot, '$.audience.name') AS audience_name,
           json_extract(run.profile_snapshot, '$.audience.scope') AS scope
    FROM generated_documents d
    JOIN generated_document_revisions r ON r.document_id = d.id AND r.revision = d.live_revision
    JOIN documentation_runs run ON run.id = r.run_id
    LEFT JOIN generated_documents source ON source.id = r.source_document_id
    WHERE d.live_url IS NOT NULL
      AND json_extract(run.profile_snapshot, '$.audience.scope') IN ('internal', 'external')
      AND json_type(run.profile_snapshot, '$.audience.id') = 'text'
      AND json_type(run.profile_snapshot, '$.audience.name') = 'text'
      AND length(trim(json_extract(run.profile_snapshot, '$.audience.id'))) > 0
"""


def search(
    conn: sqlite3.Connection,
    query: str,
    locale: str | None,
    audience: str | None,
    statement_ids: list[str] | None,
    limit: int,
) -> list[sqlite3.Row]:
    conditions = []
    joins = []
    order = []
    params: dict[str, str | int] = {"limit": limit + 1}
    if audience is None:
        conditions.append("p.scope = 'external'")
    else:
        conditions.append("p.audience_id = :audience")
        params["audience"] = audience
    if locale is not None:
        conditions.append("p.locale = :locale")
        params["locale"] = locale
    if query.strip():
        terms = _terms(query) - survey.STOPWORDS
        if not terms:
            return []
        params["terms"] = json.dumps(sorted(terms))
        joins.append(
            "JOIN (SELECT document_id, sum(1 + 4 * in_title) AS score FROM published_terms "
            "WHERE term IN (SELECT value FROM json_each(:terms)) GROUP BY document_id) "
            "t ON t.document_id = p.id"
        )
        order.append("t.score DESC")
    if statement_ids is not None:
        params["ids"] = json.dumps(statement_ids)
        joins.append(
            "JOIN (SELECT document_id, count(*) AS matches FROM published_citations "
            "WHERE statement_id IN (SELECT value FROM json_each(:ids)) GROUP BY document_id) "
            "c ON c.document_id = p.id"
        )
        order.append("c.matches DESC")
    order.extend(["p.title", "p.id"])
    return conn.execute(
        f"WITH live AS ({_LIVE}) SELECT p.*, rev.body FROM live p "
        "JOIN generated_document_revisions rev ON rev.document_id = p.id AND rev.revision = p.revision "
        + " ".join(joins)
        + " WHERE "
        + " AND ".join(conditions)
        + " ORDER BY "
        + ", ".join(order)
        + " LIMIT :limit",
        params,
    ).fetchall()


LINK_LIMIT = 3


def for_answer(
    conn: sqlite3.Connection, question: str, ids: Iterable[str]
) -> list[sqlite3.Row]:
    """The guides sharing most statements with an answer, in every live language.

    A guide's languages stay together, the one closest to the question's words
    first, and count once toward `LINK_LIMIT`. A translation is listed even when
    only another language of its guide cites the answer's statements.
    """
    rows = conn.execute(
        f"""
        WITH live AS ({_LIVE}), cited AS (
            SELECT p.group_id, count(DISTINCT c.statement_id) AS matches
            FROM published_citations c JOIN live p ON p.id = c.document_id
            WHERE c.statement_id IN (SELECT value FROM json_each(:ids))
              AND p.scope = 'external'
            GROUP BY p.group_id
        ), worded AS (
            SELECT document_id, sum(1 + 4 * in_title) AS score FROM published_terms
            WHERE term IN (SELECT value FROM json_each(:terms))
            GROUP BY document_id
        )
        SELECT p.*, ifnull(worded.score, 0) AS score
        FROM live p JOIN cited ON cited.group_id = p.group_id
        LEFT JOIN worded ON worded.document_id = p.id
        WHERE p.scope = 'external'
        ORDER BY cited.matches DESC, score DESC, p.title, p.id
        """,
        {
            "ids": json.dumps(list(ids)),
            "terms": json.dumps(sorted(_terms(question) - survey.STOPWORDS)),
        },
    ).fetchall()
    guides: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        guides.setdefault(row["group_id"], []).append(row)
    return [row for rows in list(guides.values())[:LINK_LIMIT] for row in rows]


def citing(conn: sqlite3.Connection, ids: Iterable[str]) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        WITH live AS ({_LIVE}), ranked AS (
            SELECT c.statement_id, p.*,
                   row_number() OVER (PARTITION BY c.statement_id ORDER BY p.title, p.id) AS position,
                   count(*) OVER (PARTITION BY c.statement_id) AS total
            FROM published_citations c JOIN live p ON p.id = c.document_id
            WHERE c.statement_id IN (SELECT value FROM json_each(?))
              AND p.scope = 'external'
        )
        SELECT * FROM ranked WHERE position <= ? ORDER BY statement_id, position
        """,
        (json.dumps(list(ids)), LINK_LIMIT),
    ).fetchall()
