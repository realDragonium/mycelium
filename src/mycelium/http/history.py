"""The activity feed route; `server.history.get_history` builds the feed for
the web app and agents alike."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from .. import server, store
from ..request_timing import TimedRoute
from ..store.read_models import activity_graph

router = APIRouter(route_class=TimedRoute)


@router.get("/api/history")
def get_history(
    limit: int = 50,
    offset: int = 0,
    op: str | None = None,
    target_kind: str | None = None,
    q: str | None = None,
    context: bool = False,
    selected: str | None = None,
) -> dict[str, Any]:
    result = server.get_history(
        limit=limit, offset=offset, op=op, target_kind=target_kind, q=q
    )
    if context:
        targets = {
            str(e["event_id"]): (e["target_kind"], e["target_id"])
            for e in result["events"]
        }
        result["context"] = activity_graph(
            store.substrate_connection(),
            list(targets.values()),
            targets.get(selected) if selected else None,
        )
    return result
