"""Draft lifecycle over HTTP: list, inspect, edit, submit, approve, reject,
reopen, withdraw.

Drafts are pending change sets submitted by drafters (or anyone passing an
explicit `draft_id` to a write tool). Curators review and either approve
(replay the ops against the substrate) or reject (drop them without
applying). Status is derived from terminal timestamps + decision, the same
pattern as knowledge gaps.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import auth, drafts_store, runtime, server
from ..draft_review_store import Application, Label
from ..request_timing import TimedRoute
from ..server import draft_decisions
from ..server.draft_queue import auto_draft_session
from ..server.drafts import submit, withdraw
from .access import _enforce_curator, _require_principal

router = APIRouter(route_class=TimedRoute)


@router.get("/api/draft-queue")
def draft_queue(
    request: Request,
    queue: drafts_store.DraftQueue = "active",
    page: int = Query(1, ge=1, le=1000000000),
    q: str = "",
    submitted_only: bool = False,
) -> dict[str, object]:
    _require_principal(request)
    authors = {
        r["id"]: r["name"] for r in auth.list_users(runtime.auth_db()) if r["name"]
    }
    return drafts_store.draft_queue(
        runtime.drafts_db(), queue, page, q, authors, submitted_only
    )


@router.get("/api/drafts")
def list_drafts(
    request: Request,
    status: str | None = None,
    label: Label | None = None,
    application: Application | None = None,
) -> dict[str, Any]:
    """List drafts, newest first. `status` filters to one of:
    open / submitted / approved / rejected / withdrawn / all (default);
    `label` and `application` to the latest review assessment's.
    """
    _require_principal(request)

    conn = runtime.drafts_db()
    status = status or "all"
    if status not in ("all", "open", "submitted", "approved", "rejected", "withdrawn"):
        raise HTTPException(
            status_code=400,
            detail="status must be one of: all, open, submitted, approved, rejected, withdrawn",
        )
    return {
        "drafts": drafts_store.list_draft_summaries(
            conn, status=status, label=label, application=application
        )
    }


@router.get("/api/me/draft")
def my_open_draft(request: Request) -> dict[str, Any]:
    """The caller's open draft that drafted writes go onto, with its operation
    count, or null. The web app shows it while "Propose as draft" is on."""
    p = _require_principal(request)

    conn = runtime.drafts_db()
    row = drafts_store.find_open_session_draft(conn, auto_draft_session(p), p.id)
    if row is None:
        return {"draft": None}
    ops = drafts_store.list_ops(conn, row["id"])
    return {"draft": {"id": row["id"], "op_count": len(ops)}}


@router.get("/api/drafts/{draft_id}")
def get_draft_detail(
    draft_id: str, request: Request, preview: bool = False
) -> dict[str, Any]:
    _require_principal(request)

    conn = runtime.drafts_db()
    row, ops = drafts_store.get_draft_snapshot(conn, draft_id)
    if row is None:
        raise HTTPException(status_code=404, detail="draft not found")
    decisions = drafts_store.list_decisions(conn, draft_id)
    draft: dict[str, object] = dict(
        drafts_store.serialize_draft(row, ops=ops, decisions=decisions)
    )
    if preview:
        from .. import store
        from ..server import draft_review
        from ..store.read_models import review_graph

        with store.write_lock():
            records = draft_review._knowledge_preconditions(ops)
            draft["knowledge_version"] = draft_review.knowledge_version(records)
            draft["context"] = review_graph(
                runtime.db(),
                {r["id"] for r in records if r["kind"] == "statement"},
                {r["id"] for r in records if r["kind"] == "entity"},
            )
    if row["decision"] == "approved":
        return {
            "draft": {**draft, "records": drafts_store.applied_records(conn, draft_id)}
        }
    return {"draft": draft}


class DraftOpEditBody(BaseModel):
    payload: dict[str, Any]
    expected_revision: int | None = None


@router.patch("/api/drafts/{draft_id}/ops/{operation_ref}")
def edit_draft_op(
    draft_id: str, operation_ref: str, body: DraftOpEditBody, request: Request
) -> dict[str, Any]:
    """Replace an op's payload on an open or submitted draft."""
    _enforce_curator(request, action="editing a draft operation")
    receipt = server.revise_draft_operation(
        draft_id, operation_ref, body.payload, body.expected_revision
    )
    return {"ok": True, "revision": receipt["revision"]}


@router.delete("/api/drafts/{draft_id}/ops/{operation_ref}")
def remove_draft_op_http(
    draft_id: str,
    operation_ref: str,
    request: Request,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    _enforce_curator(request, action="removing a draft operation")
    receipt = server.strike_draft_operation(draft_id, operation_ref, expected_revision)
    return {"ok": True, "revision": receipt["revision"]}


@router.post("/api/drafts/{draft_id}/submit")
def submit_draft_http(
    draft_id: str, request: Request, expected_revision: int | None = None
) -> dict[str, Any]:
    try:
        submit(draft_id, _require_principal(request), expected_revision)
    except LookupError as ex:
        raise HTTPException(status_code=404, detail="draft not found") from ex
    return {"ok": True}


@router.post("/api/drafts/{draft_id}/approve")
def approve_draft(
    draft_id: str,
    request: Request,
    expected_revision: int | None = None,
    expected_knowledge: str | None = None,
) -> dict[str, Any]:
    """Replay the draft's ops against the substrate as the curator.

    Requires real writer+ (not drafter — see `_enforce_curator`).
    All-or-nothing: a single op failure halts replay and leaves the
    draft in its prior state so the curator can edit and retry. When a
    tool refuses statements (the phrasing linter), the 422 detail lists
    each one under `rejections` so the curator can fix them.
    """
    p = _enforce_curator(request)

    try:
        result = server.approve_draft(
            draft_id,
            decided_by=p.id,
            note=drafts_store.decision_note(p.id),
            expected_revision=expected_revision,
            expected_knowledge=expected_knowledge,
        )
    except (
        drafts_store.ActiveApplicationError,
        drafts_store.StaleDraftRevisionError,
    ) as ex:
        raise HTTPException(status_code=409, detail=str(ex)) from ex
    except server.DraftOpsRejectedError as ex:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Nothing was applied: fix or discard the refused "
                "statements, then approve again.",
                "rejections": ex.rejections,
            },
        ) from ex
    except (ValueError, RuntimeError) as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    return {"ok": True, **result}


@router.post("/api/drafts/{draft_id}/reject")
def reject_draft(
    draft_id: str, request: Request, expected_revision: int | None = None
) -> dict[str, Any]:
    p = _enforce_curator(request)

    if drafts_store.get_draft(runtime.drafts_db(), draft_id) is None:
        raise HTTPException(status_code=404, detail="draft not found")
    draft_decisions.reject(
        draft_id, drafts_store.decision_note(p.id), expected_revision
    )
    return {"ok": True}


class DraftReopenBody(BaseModel):
    reason: str = Field(min_length=1, max_length=draft_decisions.MAX_REASON)


@router.post("/api/drafts/{draft_id}/reopen")
def reopen_draft(
    draft_id: str, body: DraftReopenBody, request: Request
) -> dict[str, Any]:
    """Return a rejected draft to submitted so it can be decided again."""
    p = _enforce_curator(request, action="reopening a draft")

    if drafts_store.get_draft(runtime.drafts_db(), draft_id) is None:
        raise HTTPException(status_code=404, detail="draft not found")
    draft_decisions.reopen(
        draft_id, drafts_store.decision_note(p.id, reason=body.reason.strip())
    )
    return {"ok": True}


@router.post("/api/drafts/{draft_id}/withdraw")
def withdraw_draft(
    draft_id: str, request: Request, expected_revision: int | None = None
) -> dict[str, Any]:
    try:
        withdraw(draft_id, _require_principal(request), expected_revision)
    except LookupError as ex:
        raise HTTPException(status_code=404, detail=str(ex)) from ex
    return {"ok": True}
