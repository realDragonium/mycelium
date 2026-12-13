"""Admin snapshot of work recorded by the existing queues."""

from __future__ import annotations

import sqlite3
from typing import Literal

from pydantic import BaseModel

from . import draft_review_settings, quarantine, setup_checklist, timestamps, workers


class Job(BaseModel):
    kind: str
    id: str
    status: Literal[
        "queued",
        "running",
        "waiting",
        "claimed",
        "in_review",
        "failed",
        "nothing_written",
        "delivery_failed",
    ]
    updated_at: str
    reason: str | None
    target: Literal["run", "draft", "plan"] | None
    target_id: str | None
    agent_id: str | None


class Operations(BaseModel):
    workers: list[workers.WorkerStatus]
    blocked: list[setup_checklist.Blocked]
    quarantine: bool
    active: list[Job]
    active_count: int
    recent: list[Job]


# A delegated run and its agent task are one job. Only project operational
# fields: prompts, agent briefs, review evidence and draft bodies stay private.
_JOBS = """
WITH work(kind, id, status, updated_at, reason, target, target_id) AS (
    SELECT 'ingest', id, status, updated_at, reason, NULL, NULL
    FROM ingest_runs WHERE status IN ('queued', 'running', 'failed')
    UNION ALL
    SELECT 'documentation', id,
        CASE WHEN delivery = 'failed' THEN 'delivery_failed'
             WHEN finished_at IS NOT NULL THEN outcome
             WHEN started_at IS NULL THEN 'queued' ELSE 'running' END,
        coalesce(finished_at, started_at, created_at),
        coalesce(delivery_error, error), 'run', id
    FROM documentation_runs
    WHERE finished_at IS NULL OR delivery = 'failed'
       OR (outcome IN ('failed', 'nothing_written') AND recovery IS NOT 'retried')
    UNION ALL
    SELECT 'documentation_planning', id, coalesce(outcome, 'running'),
        coalesce(finished_at, created_at), error, 'plan', guideline_set
    FROM documentation_plans WHERE finished_at IS NULL OR outcome = 'failed'
    UNION ALL
    SELECT 'draft_review', json_extract(review_assessment_json, '$.run_id'),
        json_extract(review_assessment_json, '$.status'),
        coalesce(json_extract(review_assessment_json, '$.finished_at'),
                 json_extract(review_assessment_json, '$.started_at'), submitted_at),
        json_extract(review_assessment_json, '$.detail'), 'draft', id
    FROM drafts WHERE submitted_at IS NOT NULL AND decided_at IS NULL
        AND json_extract(review_assessment_json, '$.status') IN ('running', 'failed')
), tasks AS (
    SELECT id, subject_id, kind, updated_at,
        CASE WHEN status = 'claimed' AND expires_at <= :now THEN 'waiting' ELSE status END AS status,
        coalesce(error, release_reason) AS reason,
        -- A writer in review waits on a second task for the same run.
        row_number() OVER (PARTITION BY subject_id ORDER BY
            status = 'failed', status = 'in_review', updated_at DESC, id) AS priority
    FROM agent_tasks WHERE finished_at IS NULL OR status = 'failed'
), jobs AS (
    SELECT w.kind, w.id, coalesce(t.status, w.status) AS status,
        coalesce(t.updated_at, w.updated_at) AS updated_at,
        coalesce(t.reason, w.reason) AS reason, w.target, w.target_id, t.id AS agent_id
    FROM work w LEFT JOIN tasks t ON w.id = t.subject_id AND t.priority = 1 AND t.status != 'failed'
    UNION ALL
    SELECT kind, id, status, updated_at, reason, NULL, NULL, id
    FROM tasks WHERE subject_id IS NULL OR NOT EXISTS (SELECT 1 FROM work WHERE id = subject_id)
), grouped AS (
    SELECT *, status IN ('failed', 'delivery_failed', 'nothing_written') AS failed FROM jobs
), ranked AS (
    SELECT *, count(*) OVER (PARTITION BY failed) AS total,
        row_number() OVER (PARTITION BY failed ORDER BY updated_at DESC, id) AS position
    FROM grouped
)
SELECT * FROM ranked WHERE position <= CASE WHEN failed THEN 10 ELSE 50 END
ORDER BY failed, position
"""


def snapshot(drafts: sqlite3.Connection, prompts: sqlite3.Connection) -> Operations:
    controls, _ = draft_review_settings.editable_controls(prompts)
    result = Operations(
        workers=workers.statuses(),
        blocked=setup_checklist.blocked(controls.mode, prompts),
        quarantine=quarantine.active(),
        active=[],
        active_count=0,
        recent=[],
    )
    for row in drafts.execute(_JOBS, {"now": timestamps.now()}):
        job = Job.model_validate(dict(row))
        if row["failed"]:
            result.recent.append(job)
        else:
            result.active_count = row["total"]
            result.active.append(job)
    return result
