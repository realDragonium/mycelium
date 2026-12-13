"""Requester-owned ingestion runs. The synchronous ingest tool stays independent."""

from __future__ import annotations

import logging
import re
from typing import Literal

from pydantic import BaseModel

from .. import admission, ingest, model_settings, store, timestamps, workers
from ..ingest.draft import InProcessDraftEmitter
from ..ingest.schema import ExtractionSummary, summarize
from ..runtime import drafts_db
from . import systems
from .drafts import _auto_submit
from .model_loops import _requester, ingest_config
from .registry import tool

_runs = workers.Runs("ingest")
_log = logging.getLogger(__name__)


class Ingestion(BaseModel):
    id: str
    status: Literal[
        "queued", "running", "waiting", "claimed", "in_review", "done", "failed"
    ]
    attempt: int
    title: str | None
    summary: ExtractionSummary | None
    updated_at: str
    reason: str | None
    draft_id: str | None
    alias_draft_id: str | None
    submitted_for_review: bool
    agent_task: str | None


class History(BaseModel):
    runs: list[Ingestion]
    has_more: bool


_HISTORY = """
SELECT i.id, i.attempt, i.title, coalesce(i.summary, json_extract(a.result, '$.summary')) AS summary, coalesce(a.updated_at, i.updated_at) AS updated_at,
    CASE WHEN a.status = 'claimed' AND a.expires_at <= :now THEN 'waiting'
         ELSE coalesce(a.status, i.status) END AS status,
    coalesce(i.draft_id, i.alias_draft_id) AS draft_id, i.alias_draft_id,
    coalesce(a.error, json_extract(a.result, '$.reason'), a.release_reason, i.reason) AS reason,
    coalesce(json_extract(a.result, '$.submitted_for_review'), i.submitted_for_review)
        AS submitted_for_review, a.id AS agent_task
FROM ingest_runs i LEFT JOIN agent_tasks a ON i.status = 'agent' AND a.id = (
    SELECT id FROM agent_tasks WHERE subject_id = i.id ORDER BY created_at DESC, rowid DESC LIMIT 1
)
WHERE i.requested_by IS :owner AND (:id IS NULL OR i.id = :id)
ORDER BY updated_at DESC, i.rowid DESC LIMIT 21 OFFSET :offset
"""


def _recent(run_id: str | None, offset: int = 0) -> list[Ingestion]:
    rows = drafts_db().execute(
        _HISTORY,
        {
            "owner": _requester(),
            "id": run_id,
            "now": timestamps.now(),
            "offset": offset,
        },
    )
    result = []
    for row in rows:
        item = dict(row)
        if item["summary"]:
            item["summary"] = ExtractionSummary.model_validate_json(item["summary"])
        result.append(Ingestion.model_validate(item))
    return result


@tool(role="writer")
def list_ingestions(run_id: str | None = None, offset: int = 0) -> History:
    """Follow a run or page through your ingestions, 20 at a time, newest update first."""
    if offset < 0:
        raise ValueError("Offset must be non-negative.")
    runs = _recent(run_id, 0 if run_id else offset)
    return History(runs=runs[:20], has_more=len(runs) > 20)


@tool(role="writer")
def request_ingestion(
    text: str, request_id: str, system: str | None = None, title: str | None = None
) -> Ingestion:
    """Extract prose into a draft in the background. Supply ing_ and 32 random
    lowercase hex digits. Reuse that id only to replay the same request."""
    if not text.strip() or not re.fullmatch(r"ing_[a-f0-9]{32}", request_id):
        raise ValueError(
            "Provide text and a request_id of ing_ followed by 32 lowercase hex digits."
        )
    label = (title or "").strip() or f"Extraction of {len(text.split())} words"
    if len(label) > 120:
        raise ValueError("Title must be at most 120 characters.")
    return _start(request_id, text, system, None, label)


@tool(role="writer")
def retry_ingestion(run_id: str, attempt: int) -> Ingestion:
    """Retry a failed extraction without a draft. Pass its current attempt number."""
    return _start(run_id, None, None, attempt)


def _start(
    run_id: str,
    text: str | None,
    system: str | None,
    attempt: int | None,
    title: str | None = None,
) -> Ingestion:
    conn = drafts_db()
    with store.transaction(conn):
        existing = _recent(run_id)
        now = timestamps.now()
        if existing:
            run = existing[0]
            if attempt is None or run.attempt != attempt:
                return run
            if run.status != "failed" or run.draft_id:
                raise ValueError("Only failed runs without a draft can be retried.")
            text, system = conn.execute(
                """SELECT coalesce(source, (SELECT json_extract(state, '$.text')
                    FROM agent_tasks WHERE id = ?)), system FROM ingest_runs WHERE id = ?""",
                (run.agent_task, run_id),
            ).fetchone()
            if not text:
                raise ValueError("The original text is unavailable.")
            conn.execute(
                """UPDATE ingest_runs SET status='queued', source=?, reason=NULL, summary=NULL,
                   updated_at=?, attempt=attempt+1 WHERE id=?""",
                (text, now, run_id),
            )
        else:
            if text is None:
                raise ValueError("Ingestion not found.")
            system = systems.resolve(system)
            if not conn.execute(
                """INSERT INTO ingest_runs(id, requested_by, source, system, status, created_at, updated_at, title)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
                (run_id, _requester(), text, system, now, now, title),
            ).rowcount:
                raise ValueError("Request id unavailable.")
        selected = model_settings.require("ingest")
        if selected.external_agent:
            from ..ingest import external

            conn.execute(
                "UPDATE ingest_runs SET status='agent', source=NULL WHERE id=?",
                (run_id,),
            )
            external.queue(
                "ingest",
                external.LoopState(run_id=run_id, text=text, system=system),
                _requester(),
            )
            return _recent(run_id)[0]
        config = ingest_config(selected)
    try:
        _runs.spawn(
            f"{run_id}:{attempt}", lambda: _extract(run_id, text, system, config)
        )
    except RuntimeError:
        _fail(run_id, "Could not start extraction.")
    return _recent(run_id)[0]


def _fail(run_id: str | None, reason: str) -> None:
    with store.transaction(drafts_db()) as conn:
        conn.execute(
            """UPDATE ingest_runs SET updated_at=?,
                status=CASE WHEN draft_id IS NULL AND alias_draft_id IS NULL THEN 'failed' ELSE 'done' END,
                source=CASE WHEN draft_id IS NULL AND alias_draft_id IS NULL THEN source END,
                reason=CASE WHEN draft_id IS NULL AND alias_draft_id IS NULL THEN ?
                    ELSE 'Extraction stopped after creating a draft. Check it for missing changes.' END
            WHERE status IN ('queued','running') AND (? IS NULL OR id=?)""",
            (timestamps.now(), reason, run_id, run_id),
        )


def mark_interrupted() -> None:
    _fail(None, "Server restarted before extraction finished.")


def _extract(
    run_id: str, text: str, system: str | None, config: ingest.IngestConfig
) -> None:
    try:
        with admission.model_loop_slot():
            with store.transaction(drafts_db()) as conn:
                conn.execute(
                    "UPDATE ingest_runs SET status='running', updated_at=? WHERE id=?",
                    (timestamps.now(), run_id),
                )
            result = ingest.run_ingest(
                text,
                config=config,
                system=system,
                emitter=InProcessDraftEmitter(run_id),
                run_id=run_id,
            )
        reason = result.reason if isinstance(result, ingest.NothingToIngest) else None
        if reason and reason.startswith("degraded"):
            _fail(run_id, reason)
            return
        submitted = isinstance(result, ingest.DraftCreated) and _auto_submit(
            result.draft_id
        )
        with store.transaction(drafts_db()) as conn:
            conn.execute(
                """UPDATE ingest_runs SET status='done', updated_at=?, reason=?,
                   submitted_for_review=?, summary=?, source=NULL WHERE id=?""",
                (
                    timestamps.now(),
                    reason,
                    submitted,
                    summarize(result).model_dump_json(),
                    run_id,
                ),
            )
    except Exception:
        _log.exception("Ingestion %s failed", run_id)
        _fail(run_id, "Extraction failed. Check the model settings and try again.")
