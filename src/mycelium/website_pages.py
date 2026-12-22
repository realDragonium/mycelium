"""Where a generated document sits on its profile's website.

The website project owns the design. This record owns what differs per
article: its address, search description and place in the menu. Translations
share the address and position, so moving one moves the whole group. The
website decides how each locale appears in the public URL.
"""

from __future__ import annotations

import re
import sqlite3

from . import docs_store, errors

MAX_PATH = 200
MAX_DESCRIPTION = 300
_PATH = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*")


def migrate(conn: sqlite3.Connection) -> None:
    columns = {r[1] for r in conn.execute("PRAGMA table_info(generated_documents)")}
    for name, definition in (
        ("page_path", "TEXT"),
        ("page_description", "TEXT"),
        ("page_position", "INTEGER"),
        ("page_version", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            conn.execute(
                f"ALTER TABLE generated_documents ADD COLUMN {name} {definition}"
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS generated_documents_page "
        "ON generated_documents (guideline_set, page_path, ifnull(locale, '')) "
        "WHERE page_path IS NOT NULL"
    )


def metadata(row: sqlite3.Row) -> dict[str, object]:
    return {
        "website_page_version": row["page_version"],
        "website_page": None
        if row["page_path"] is None
        else {
            "path": row["page_path"],
            "description": row["page_description"],
            "position": row["page_position"],
        },
    }


def validate(
    path: str | None, description: str | None, position: int | None, locale: str | None
) -> None:
    if path is None:
        if description is not None or position is not None:
            raise ValueError("Leave description and position empty to remove a page.")
        return
    if not isinstance(path, str) or not (
        len(path) <= MAX_PATH and _PATH.fullmatch(path)
    ):
        raise ValueError(
            "Use a page path like account/sign-in: lowercase letters, digits and "
            f"hyphens, without a leading slash, at most {MAX_PATH} characters."
        )
    if (
        not isinstance(description, str)
        or not description.strip()
        or description != description.strip()
        or len(description) > MAX_DESCRIPTION
        or not description.isprintable()
    ):
        raise ValueError(
            f"Give the page a one-line description of at most {MAX_DESCRIPTION} characters."
        )
    if position is not None and (
        type(position) is not int or not 1 <= position <= 10_000
    ):
        raise ValueError("position must be a whole number from 1 to 10000.")
    if locale is None:
        raise ValueError("Set the document's language before adding it to a website.")


def _siblings(conn: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, page_path, page_position FROM generated_documents "
        "WHERE group_id = ? AND id != ? AND page_path IS NOT NULL",
        (row["group_id"], row["id"]),
    ).fetchall()


def set_page(
    conn: sqlite3.Connection,
    document_id: str,
    path: str | None,
    description: str | None,
    position: int | None,
    expected_version: int,
) -> dict[str, object]:
    """Accept an exact retry, but never let a delayed one undo a later change."""
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version must be a non-negative integer")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = docs_store.get_document(conn, document_id)
        if row is None:
            raise ValueError("generated document not found")
        validate(path, description, position, row["locale"])
        wanted = (path, description, position)
        if wanted != (row["page_path"], row["page_description"], row["page_position"]):
            if row["page_version"] != expected_version:
                raise errors.Conflict(
                    "The website page changed. Read the document again before saving."
                )
            _refuse_taken(conn, row, path)
            conn.execute(
                "UPDATE generated_documents SET page_path = ?, page_description = ?, "
                "page_position = ?, page_version = page_version + 1 WHERE id = ?",
                (*wanted, document_id),
            )
            if path is not None:
                conn.executemany(
                    "UPDATE generated_documents SET page_path = ?, page_position = ?, "
                    "page_version = page_version + 1 WHERE id = ?",
                    [
                        (path, position, other["id"])
                        for other in _siblings(conn, row)
                        if (other["page_path"], other["page_position"])
                        != (path, position)
                    ],
                )
            row = docs_store.get_document(conn, document_id)
            assert row is not None
        return {"document_id": document_id, **metadata(row)}


def _refuse_taken(conn: sqlite3.Connection, row: sqlite3.Row, path: str | None) -> None:
    """One address belongs to one article in all of its languages."""
    if path is None:
        return
    other = conn.execute(
        "SELECT title FROM generated_documents "
        "WHERE guideline_set = ? AND page_path = ? AND group_id != ? LIMIT 1",
        (row["guideline_set"], path, row["group_id"]),
    ).fetchone()
    if other:
        raise ValueError(f"{other['title']!r} already uses the page path {path}.")


def of_profile(
    conn: sqlite3.Connection, profile: str
) -> tuple[list[sqlite3.Row], list[str]]:
    """The profile's website articles, and titles of those without an address."""
    rows = conn.execute(
        "SELECT * FROM generated_documents WHERE guideline_set = ? "
        "ORDER BY page_path, locale, title",
        (profile,),
    ).fetchall()
    placed = [row for row in rows if row["page_path"] is not None]
    return placed, [str(row["title"]) for row in rows if row["page_path"] is None]


def validate_archive(conn: sqlite3.Connection) -> None:
    groups: dict[tuple[str, str], str] = {}
    addresses: dict[str, tuple[str, int | None]] = {}
    for row in conn.execute(
        "SELECT guideline_set, group_id, locale, page_path, page_description, "
        "page_position, page_version FROM generated_documents"
    ):
        version, path = row["page_version"], row["page_path"]
        if type(version) is not int or version < 0 or (path and version == 0):
            raise ValueError("invalid website page version")
        validate(path, row["page_description"], row["page_position"], row["locale"])
        if path is None:
            continue
        shared = (path, row["page_position"])
        if (
            groups.setdefault((row["guideline_set"], path), row["group_id"])
            != row["group_id"]
            or addresses.setdefault(row["group_id"], shared) != shared
        ):
            raise ValueError("conflicting website page paths")
