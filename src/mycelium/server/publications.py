from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Annotated, Any

from pydantic import Field

from .. import (
    audience_scope,
    document_freshness,
    drafts_store,
    locales,
    published_documents,
)
from ..ask.substrate import reading_evidence
from ..docgen import render
from ..runtime import db, drafts_db
from .registry import tool
from .specs import ResultLimit, _check_limit


def _links(rows: list[sqlite3.Row]) -> dict[str, dict[str, Any]]:
    unique = {row["id"]: row for row in rows}
    freshness = document_freshness.for_documents(
        drafts_db(),
        db,
        list(unique),
        revisions={key: row["revision"] for key, row in unique.items()},
    )
    return {
        key: {
            "document_id": key,
            "title": row["title"],
            "locale": row["locale"],
            "url": row["live_url"],
            "revision": row["revision"],
            "current_revision": row["current_revision"],
            "audience": {
                "id": row["audience_id"],
                "name": row["audience_name"],
                "scope": row["scope"],
            },
            "freshness": freshness[key].status,
            "translation_outdated": bool(row["translation_outdated"]),
        }
        for key, row in unique.items()
    }


@tool(
    role="reader",
    description=(
        "Find reported live guides to share with a reader. Search by question, locale, "
        "audience ID or cited statements. Returns documents and truncated. Each result "
        "describes the deployed revision, including url, description and freshness. "
        "Check audience, locale, freshness and translation_outdated before sharing. "
        "Use statements as evidence."
    ),
)
def search_published_documents(
    query: Annotated[
        str,
        Field(
            max_length=2000,
            description="Question or keywords in the deployed title or body. Omit for filters alone.",
        ),
    ] = "",
    locale: Annotated[
        locales.Locale | None,
        Field(description="Exact language tag, e.g. en-GB. No language fallback."),
    ] = None,
    audience: Annotated[
        str | None,
        Field(
            description="Exact deployed audience ID. Defaults to external audiences only."
        ),
    ] = None,
    statement_ids: Annotated[
        list[str] | None,
        Field(
            max_length=100,
            description="Require at least one of these citations in the deployed revision.",
        ),
    ] = None,
    limit: ResultLimit = 5,
) -> dict[str, Any]:
    _check_limit(limit)
    if audience_scope.active() is not None or reading_evidence.get():
        raise PermissionError("Published documents cannot be used as evidence")
    rows = published_documents.search(
        drafts_db(),
        query,
        locales.normalize(locale) if locale is not None else None,
        audience,
        statement_ids,
        limit,
    )
    links = _links(rows[:limit])
    return {
        "documents": [
            {
                **links[row["id"]],
                "description": render.shortened(
                    render.lead_paragraph(row["body"]), 240
                ),
            }
            for row in rows[:limit]
        ],
        "truncated": len(rows) > limit,
    }


def _shareable() -> bool:
    return (
        not reading_evidence.get()
        and audience_scope.active() is None
        and drafts_store.is_configured()
    )


def guides_for_answer(question: str, statement_ids: list[str]) -> list[dict[str, Any]]:
    """Live external guides citing the statements an Ask answer rests on."""
    if not statement_ids or not _shareable():
        return []
    rows = published_documents.for_answer(drafts_db(), question, statement_ids)
    return list(_links(rows).values())


def attach_publications(statements: list[dict[str, Any]]) -> None:
    if not statements or not _shareable():
        return
    rows = published_documents.citing(drafts_db(), {s["id"] for s in statements})
    if not rows:
        return
    links = _links(rows)
    by_statement: dict[str, list[dict[str, Any]]] = defaultdict(list)
    totals = {}
    for row in rows:
        by_statement[row["statement_id"]].append(links[row["id"]])
        totals[row["statement_id"]] = row["total"]
    for statement in statements:
        sid = statement["id"]
        if sid in by_statement:
            statement["published_documents"] = by_statement[sid]
            if totals[sid] > published_documents.LINK_LIMIT:
                statement["published_documents_truncated"] = totals[sid]
