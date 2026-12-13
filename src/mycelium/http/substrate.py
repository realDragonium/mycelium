"""Read models for the bundled web UI.

Deliberately not `@tool`s: they are shaped for a browser, not for an AI
consumer composing primitives over MCP.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from .. import document_maintenance, drafts_store, runtime, store
from ..request_timing import TimedRoute
from ..store.read_models import BrowseTab, browse_page, statement_filters
from .access import _require_principal

router = APIRouter(route_class=TimedRoute)


@router.get("/api/statement-filters")
def get_statement_filters() -> dict[str, object]:
    return statement_filters(store.substrate_connection())


@router.get("/api/browse")
def browse(
    tab: BrowseTab = "statement",
    page: int = Query(1, ge=1, le=1000000000),
    q: str = "",
    hidden: Annotated[list[str] | None, Query()] = None,
    system: str = "all",
) -> dict[str, object]:
    return browse_page(store.substrate_connection(), tab, page, q, hidden or [], system)


@router.get("/api/data")
def get_substrate_dump() -> dict[str, Any]:
    """Dump the entire substrate in the shape the UI expects.

    See `store.substrate_dump` for the returned shape.
    """
    return store.substrate_dump(store.substrate_connection())


@router.get("/api/graph/concepts")
def get_graph_concepts() -> dict[str, Any]:
    """What the graph views offer to open on: every entity with its
    statement and entity-link counts, most mentioned first."""
    conn = store.substrate_connection()
    return {
        "concepts": store.concept_degrees(conn),
        "statements": store.count_statements(conn),
    }


@router.get("/api/graph/neighbourhood")
def get_graph_neighbourhood(focus: str, detail: bool = False) -> dict[str, Any]:
    """The part of `/api/data` around one entity or statement, which is what
    a graph view shows unless asked for everything."""
    part = store.dump_neighbourhood(store.substrate_connection(), focus, detail=detail)
    if part is None:
        raise HTTPException(status_code=404, detail=f"no entity or statement {focus}")
    return part


@router.get("/api/queue-summary")
def get_queue_summary(request: Request, seen: str = "") -> dict[str, int]:
    """Counts for Home and navigation since this browser last opened Updates."""
    _require_principal(request)
    drafts = runtime.drafts_db()
    return {
        **drafts_store.draft_counts(drafts),
        "gaps": store.count_open_gaps(store.substrate_connection()),
        "document_updates": document_maintenance.count_updates(drafts, seen),
    }


@router.get("/api/substrate-counts")
def get_substrate_counts() -> store.SubstrateCounts:
    """What Home shows of the substrate, without the dump behind it."""
    return store.substrate_counts(store.substrate_connection())


@router.get("/api/entity-positions", include_in_schema=False)
def get_entity_positions() -> Any:
    """Stream the baked entity layout JSON.

    The bake artifact lives in the data dir (next to the substrate
    DB), not the source tree — so deploys can't accidentally wipe
    it and the systemd hardening's read-only-system protection
    permits the bake to write. The UI fetches from this route
    instead of a static /ui/data/ path; the URL is stable even if
    we change where the file lives on disk.
    """
    from fastapi.responses import FileResponse
    from fastapi.responses import JSONResponse as _JSON

    path = runtime.baker().output_path()
    if not path.exists():
        return _JSON(
            status_code=404, content={"detail": "entity positions not baked yet"}
        )
    return FileResponse(path, media_type="application/json")
