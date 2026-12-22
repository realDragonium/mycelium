"""Portable document history, excluding unrelated draft operations and auth data."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from . import docs_store, published_documents, website_pages
from .docgen.schema import STORED_FLOWS, STORED_LINKS

DB_NAME = "mycelium-drafts.db"
FILE_NAME = "documentation.json"
_VERSION_1_TABLES = (
    "documentation_runs",
    "generated_documents",
    "generated_document_revisions",
    "generated_document_deliveries",
)
_VERSION_2_TABLES = (
    *_VERSION_1_TABLES,
    "documentation_plans",
    "documentation_plan_items",
    "documentation_plan_dismissals",
)
_VERSION_3_TABLES = (*_VERSION_2_TABLES, "document_maintenance")
#: Work outside agents still owe the runs and plans above.
TABLES = (*_VERSION_3_TABLES, "agent_tasks")


class Archive(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int
    tables: dict[str, list[dict[str, str | int | float | None]]]


def write(conn: sqlite3.Connection, staging: Path) -> dict[str, int]:
    archive = Archive(
        version=4,
        tables={
            table: [
                dict(row)
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in TABLES
        },
    )
    (staging / FILE_NAME).write_text(archive.model_dump_json(), encoding="utf-8")
    return {table: len(rows) for table, rows in archive.tables.items()}


def prepare(staging: Path, *, required: bool) -> Path | None:
    """Validate into a fresh DB before a force restore touches the target."""
    path = staging / FILE_NAME
    if not path.exists():
        if required:
            raise ValueError("archive is missing required documentation.json")
        return None
    archive = Archive.model_validate_json(path.read_text(encoding="utf-8"))
    expected = {
        1: _VERSION_1_TABLES,
        2: _VERSION_2_TABLES,
        3: _VERSION_3_TABLES,
        4: TABLES,
    }.get(archive.version)
    if expected is None or set(archive.tables) != set(expected):
        raise ValueError("unsupported documentation archive version or tables")
    prepared = staging / "documentation-validated.db"
    with closing(docs_store.connect(prepared)) as conn:
        docs_store.migrate(conn)
        with conn:
            for table in expected:
                _insert_rows(conn, table, archive.tables[table])
            docs_store.backfill_locales(conn)
            _validate_history(conn)
    return prepared


def _insert_rows(
    conn: sqlite3.Connection,
    table: str,
    rows: list[dict[str, str | int | float | None]],
) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for row in rows:
        if not row or set(row) - columns:
            raise ValueError(f"invalid columns in documentation archive: {table}")
        names = list(row)
        conn.execute(
            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})",
            [row[name] for name in names],
        )


def _validate_history(conn: sqlite3.Connection) -> None:
    missing = conn.execute(
        "SELECT d.id FROM generated_documents d LEFT JOIN generated_document_revisions r "
        "ON r.document_id = d.id AND r.revision = d.current_revision "
        "WHERE r.document_id IS NULL OR "
        + " OR ".join(
            f"r.{field} IS NOT d.{field}"
            for field in (
                "body",
                "slug",
                "locale",
                "title",
                "guideline_set",
                "document_type",
                "statement_ids",
                "review",
            )
        )
        + " LIMIT 1"
    ).fetchone()
    if missing:
        raise ValueError("documentation archive has an inconsistent current revision")
    for table in ("generated_document_revisions", "generated_document_deliveries"):
        orphan = conn.execute(
            f"SELECT r.document_id FROM {table} r LEFT JOIN generated_documents d "
            "ON d.id = r.document_id WHERE d.id IS NULL LIMIT 1"
        ).fetchone()
        if orphan:
            raise ValueError("documentation archive contains orphaned history")
    missing_receipt_revision = conn.execute(
        "SELECT p.document_id FROM generated_document_deliveries p "
        "LEFT JOIN generated_document_revisions r "
        "ON r.document_id = p.document_id AND r.revision = p.revision "
        "WHERE r.document_id IS NULL LIMIT 1"
    ).fetchone()
    if missing_receipt_revision:
        raise ValueError(
            "documentation archive contains a receipt without its revision"
        )
    missing_published = conn.execute(
        "SELECT d.id FROM generated_documents d "
        "LEFT JOIN generated_document_deliveries p "
        "ON p.document_id = d.id AND p.revision = d.published_revision "
        "WHERE d.published_revision IS NOT NULL AND p.document_id IS NULL LIMIT 1"
    ).fetchone()
    if missing_published:
        raise ValueError("documentation archive is missing a publication receipt")
    missing_source = conn.execute(
        "SELECT 1 FROM generated_document_revisions r "
        "JOIN generated_documents d ON d.id = r.document_id "
        "LEFT JOIN generated_document_revisions s ON s.document_id = r.source_document_id "
        "AND s.revision = r.source_revision "
        "LEFT JOIN generated_documents source ON source.id = s.document_id "
        "WHERE (r.source_document_id IS NOT NULL OR r.source_revision IS NOT NULL) "
        "AND (s.document_id IS NULL OR source.group_id != d.group_id OR source.id = d.id "
        "OR source.guideline_set != d.guideline_set OR source.document_type != d.document_type) LIMIT 1"
    ).fetchone()
    if missing_source:
        raise ValueError("documentation archive has an invalid translation source")
    _validate_json(conn)
    _validate_links_and_flows(conn)
    _validate_publication(conn)
    website_pages.validate_archive(conn)
    for row in conn.execute(
        "SELECT id, live_url, live_revision, publication_version FROM generated_documents"
    ):
        version = row["publication_version"]
        if (
            type(version) is not int
            or version < 0
            or (row["live_url"] is not None and version == 0)
        ):
            raise ValueError("invalid publication version")
        docs_store.validate_publication(
            conn, row["id"], row["live_url"], row["live_revision"]
        )


def _validate_publication(conn: sqlite3.Connection) -> None:
    fields = {
        "delivery_destination": "destination",
        "delivery_path": "path",
        "delivery_reference": "reference",
        "delivery_content_revision": "content_revision",
        "delivery_target": "target",
        "delivery_binding": "binding",
    }
    columns = ", ".join(
        f"d.{current}, p.{receipt} AS receipt_{receipt}"
        for current, receipt in fields.items()
    )
    for row in conn.execute(
        f"SELECT {columns} FROM generated_documents d "
        "JOIN generated_document_deliveries p ON p.document_id = d.id "
        "AND p.revision = d.published_revision"
    ):
        for current, receipt in fields.items():
            actual, expected = row[current], row[f"receipt_{receipt}"]
            if current == "delivery_target":
                actual = json.loads(actual) if actual is not None else None
                expected = json.loads(expected)
            if actual != expected:
                raise ValueError(
                    "documentation publication metadata differs from its receipt"
                )


def _validate_links_and_flows(conn: sqlite3.Connection) -> None:
    """What a body refers to travels beside it, for a revision and for a
    run's draft. A flow that does not parse could not be rendered or checked
    for changes after the restore."""
    for table, links, flows in (
        ("generated_document_revisions", "concept_links", "flows"),
        ("documentation_runs", "draft_concept_links", "draft_flows"),
    ):
        for row in conn.execute(
            f"SELECT {links}, {flows} FROM {table} "
            f"WHERE {links} IS NOT NULL OR {flows} IS NOT NULL"
        ):
            try:
                STORED_LINKS.validate_json(row[links] or "[]")
                stored = STORED_FLOWS.validate_json(row[flows] or "[]")
            except ValidationError as exc:
                raise ValueError(
                    f"invalid documentation archive links or flows: {table}"
                ) from exc
            names = [flow.name for flow in stored]
            if len(names) != len(set(names)):
                raise ValueError(
                    f"documentation archive holds a flow name twice: {table}"
                )


def _validate_json(conn: sqlite3.Connection) -> None:
    fields: dict[str, dict[str, type[list[object]] | type[dict[str, object]]]] = {
        "generated_documents": {
            "statement_ids": list,
            "review": dict,
            "delivery_target": dict,
        },
        "generated_document_revisions": {"statement_ids": list, "review": dict},
        "generated_document_deliveries": {"target": dict},
        "documentation_runs": {"profile_revisions": dict, "profile_snapshot": dict},
    }
    for table, types in fields.items():
        binding_column = {
            "generated_documents": "delivery_binding",
            "generated_document_deliveries": "binding",
        }.get(table)
        selected = [*types, *([binding_column] if binding_column else [])]
        for row in conn.execute(f"SELECT {', '.join(selected)} FROM {table}"):
            for field, expected in types.items():
                if row[field] is None and field == "delivery_target":
                    continue
                value = json.loads(row[field])
                if not isinstance(value, expected):
                    raise ValueError(
                        f"invalid documentation archive JSON: {table}.{field}"
                    )
                if field == "statement_ids" and any(
                    not isinstance(item, str) for item in value
                ):
                    raise ValueError("invalid documentation statement ids")
                unresolved_legacy = (
                    value == {}
                    and binding_column is not None
                    and row[binding_column] is None
                )
                if (
                    field in ("target", "delivery_target")
                    and not unresolved_legacy
                    and not (
                        isinstance(value, dict)
                        and all(
                            isinstance(value.get(key), str) and value[key]
                            for key in ("host", "owner", "repo", "base_branch")
                        )
                    )
                ):
                    raise ValueError("invalid documentation delivery coordinates")


def restore(data_dir: Path, prepared: Path | None) -> None:
    path = data_dir / DB_NAME
    if prepared is None and not path.exists():
        return
    with closing(docs_store.connect(path)) as conn:
        docs_store.migrate(conn)
        with conn:
            for table in reversed(TABLES):
                conn.execute(f"DELETE FROM {table}")
            if prepared is not None:
                with closing(docs_store.connect(prepared)) as source:
                    for table in TABLES:
                        _insert_rows(
                            conn,
                            table,
                            [
                                dict(row)
                                for row in source.execute(f"SELECT * FROM {table}")
                            ],
                        )
            published_documents.reindex(conn)
