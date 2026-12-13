"""Admin snapshot of work recorded by the existing queues."""

from __future__ import annotations

import sqlite3
from typing import Literal

from pydantic import BaseModel

from . import (
    agent_tasks,
    draft_review_settings,
    quarantine,
    setup_checklist,
    timestamps,
    workers,
)

JobStatus = Literal[
    "queued",
    "running",
    "waiting",
    "claimed",
    "in_review",
    "failed",
    "nothing_written",
    "delivery_failed",
    "recovered",
]
StatusFilter = JobStatus | Literal["active", "attention", "agent"]


class Job(BaseModel):
    kind: str
    id: str
    status: JobStatus
    created_at: str
    updated_at: str
    reason: str | None
    target: Literal["run", "draft", "plan", "ingest", "document"] | None
    target_id: str | None
    agent_id: str | None


class Operations(BaseModel):
    as_of: str
    total: int = 0
    workers: list[workers.WorkerStatus]
    blocked: list[setup_checklist.Blocked]
    quarantine: bool
    active: list[Job]
    active_count: int
    recent: list[Job]


# A delegated run and its agent task are one job. Only project operational
# fields: prompts, agent briefs, review evidence and draft bodies stay private.
_JOBS = """
WITH work(kind, id, status, created_at, updated_at, reason, target, target_id, agent_id) AS (
    SELECT 'ingest', i.id,
        CASE WHEN a.status = 'claimed' AND a.expires_at <= :now THEN 'waiting'
             WHEN coalesce(a.status,i.status) = 'done' THEN 'recovered'
             ELSE coalesce(a.status,i.status) END,
        i.created_at, coalesce(a.updated_at,i.updated_at), coalesce(a.error,a.release_reason,i.reason),
        CASE WHEN i.requested_by = :owner THEN 'ingest' END,
        CASE WHEN i.requested_by = :owner THEN i.id END, a.id
    FROM ingest_runs i LEFT JOIN agent_tasks a ON i.status = 'agent' AND a.id = (
        SELECT id FROM agent_tasks WHERE subject_id=i.id ORDER BY created_at DESC, rowid DESC LIMIT 1
    )
    WHERE coalesce(a.status,i.status) NOT IN ('agent','done')
       OR (coalesce(a.status,i.status) = 'done' AND i.attempt > 1)
    UNION ALL
    SELECT 'documentation', r.id,
        CASE WHEN r.delivery = 'failed' AND d.published_revision = r.result_revision THEN 'recovered'
             WHEN r.delivery = 'failed' THEN 'delivery_failed'
             WHEN r.delivery IS NULL AND r.delivery_attempts>0 THEN 'queued'
             WHEN r.delivery = 'publishing' THEN 'running'
             WHEN r.outcome = 'document_written' THEN 'recovered'
             WHEN r.finished_at IS NOT NULL THEN r.outcome
             WHEN r.started_at IS NULL THEN 'queued' ELSE 'running' END,
        r.created_at, max(coalesce(r.progress_at,r.created_at),coalesce(r.finished_at,r.started_at,r.created_at)),
        coalesce(r.delivery_error,r.error),
        CASE WHEN r.delivery='failed' AND d.id IS NOT NULL THEN 'document' ELSE 'run' END,
        CASE WHEN r.delivery='failed' THEN coalesce(d.id,r.id) ELSE r.id END, NULL
    FROM documentation_runs r LEFT JOIN generated_documents d ON d.id=r.document_id
    WHERE NOT EXISTS (SELECT 1 FROM documentation_runs next WHERE next.retry_of=r.id)
      AND (r.finished_at IS NULL OR r.delivery IN ('failed','publishing')
           OR r.outcome IN ('failed','nothing_written') OR r.retry_of IS NOT NULL
           OR (r.delivery_attempts>0 AND (r.delivery IS NULL OR r.delivery='published')))
    UNION ALL
    SELECT 'documentation_planning', id, coalesce(outcome, 'running'), created_at,
        coalesce(finished_at,progress_at,created_at), error, 'plan', guideline_set, NULL
    FROM documentation_plans WHERE finished_at IS NULL OR outcome = 'failed'
    UNION ALL
    SELECT 'draft_review', json_extract(review_assessment_json, '$.run_id'),
        json_extract(review_assessment_json, '$.status'),
        coalesce(json_extract(review_assessment_json, '$.started_at'),submitted_at),
        coalesce(json_extract(review_assessment_json, '$.finished_at'),
                 json_extract(review_assessment_json, '$.progress_at'),
                 json_extract(review_assessment_json, '$.started_at'), submitted_at),
        json_extract(review_assessment_json, '$.detail'), 'draft', id, NULL
    FROM drafts WHERE submitted_at IS NOT NULL AND decided_at IS NULL
        AND json_extract(review_assessment_json, '$.status') IN ('running', 'failed')
), tasks AS (
    SELECT id, subject_id, kind, created_at, updated_at,
        CASE WHEN status = 'claimed' AND expires_at <= :now THEN 'waiting' ELSE status END AS status,
        coalesce(error, release_reason) AS reason,
        row_number() OVER (PARTITION BY subject_id ORDER BY
            status = 'failed', status = 'in_review', updated_at DESC, id) AS priority
    FROM agent_tasks WHERE (finished_at IS NULL OR status = 'failed')
        AND NOT EXISTS (SELECT 1 FROM ingest_runs WHERE id=subject_id)
), jobs AS (
    SELECT coalesce(t.kind,w.kind) AS kind, w.id, coalesce(t.status,w.status) AS status,
        w.created_at, coalesce(t.updated_at,w.updated_at) AS updated_at,
        coalesce(t.reason,w.reason) AS reason, w.target,w.target_id,coalesce(t.id,w.agent_id) AS agent_id
    FROM work w LEFT JOIN tasks t ON w.id=t.subject_id AND t.priority=1 AND (t.status!='failed' OR w.status='failed')
    UNION ALL
    SELECT kind,id,status,created_at,updated_at,reason,NULL,NULL,id
    FROM tasks WHERE subject_id IS NULL OR (
        NOT EXISTS (SELECT 1 FROM work WHERE id=subject_id)
        AND NOT EXISTS (SELECT 1 FROM documentation_runs WHERE id=subject_id)
        AND NOT EXISTS (SELECT 1 FROM draft_review_runs WHERE id=subject_id)
        AND NOT EXISTS (SELECT 1 FROM documentation_plans WHERE id=subject_id))
), grouped AS (
    SELECT *, CASE WHEN status='recovered' THEN 'recovered'
        WHEN status IN ('failed','delivery_failed','nothing_written') THEN 'attention'
        ELSE 'active' END AS category FROM jobs
), filtered AS (
    SELECT *, row_number() OVER (PARTITION BY category ORDER BY updated_at DESC,id) AS position
    FROM grouped WHERE (:kind IS NULL OR kind=:kind) AND
       (:status IS NULL OR status=:status OR category=:status OR (:status='agent' AND agent_id IS NOT NULL))
), page AS (
    SELECT * FROM filtered
    WHERE :paged OR (category='active' AND position<=50) OR (category='attention' AND position<=10)
    ORDER BY category,position LIMIT :size OFFSET :offset
)
SELECT * FROM (SELECT (SELECT count(*) FROM grouped WHERE category='active') AS active_count,
                      (SELECT count(*) FROM filtered) AS total)
LEFT JOIN page ON 1 ORDER BY category,position
"""


def snapshot(
    drafts: sqlite3.Connection,
    prompts: sqlite3.Connection,
    *,
    owner: str | None = None,
    kind: agent_tasks.Kind | None = None,
    status: StatusFilter | None = None,
    page: int | None = None,
) -> Operations:
    if page is not None and not 1 <= page <= 2**31:
        raise ValueError("Invalid job page")
    controls, _ = draft_review_settings.editable_controls(prompts)
    result = Operations(
        as_of=timestamps.now(),
        workers=workers.statuses(),
        blocked=setup_checklist.blocked(controls.mode, prompts),
        quarantine=quarantine.active(),
        active=[],
        active_count=0,
        recent=[],
    )
    paged = page is not None or kind is not None or status is not None
    for row in drafts.execute(
        _JOBS,
        {
            "now": result.as_of,
            "owner": owner,
            "kind": kind,
            "status": status,
            "paged": paged,
            "size": 30 if paged else -1,
            "offset": ((page or 1) - 1) * 30,
        },
    ):
        result.active_count = row["active_count"]
        result.total = row["total"]
        if row["id"] is None:
            continue
        job = Job.model_validate(dict(row))
        if row["category"] == "active":
            result.active.append(job)
        else:
            result.recent.append(job)
    return result
