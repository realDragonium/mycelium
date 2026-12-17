"""Work queued for outside agents instead of a server model.

An action whose model setting is External agent calls no model. It queues a
task holding what the work needs: the instructions the internal run would
use, its inputs and the shape of the result. An agent claims tasks over MCP
for `LEASE`, renewed by its next claim of that kind; an expired claim puts
the task back in the pool. The agent submits a result, which passes the same
checks the internal run's output does, or releases the task with a reason.
A submission that fails a check comes back with findings, and the agent may
try again a bounded number of times, which each kind decides. Expired claims
and releases count too: past the saved limit the task fails with the reason,
and its kind closes what it served as it would after a failed run.

Each kind plugs into the queue with a `Handler`: how a claimed task is
briefed, what it may read and how a submission is checked and kept. The
handlers live with the action they serve; `server.agent_tasks` holds the
table of them. Tasks live in the drafts database beside the documentation
runs, plans and drafts they complete.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, TypedDict, get_args

from pydantic import BaseModel, JsonValue, TypeAdapter

from . import store, timestamps

Kind = Literal[
    "documentation",
    "document_review",
    "documentation_planning",
    "plan_review",
    "audience_labelling",
    "audience_review",
    "ingest",
    "connect",
    "alias_discovery",
    "draft_review",
]
KINDS: tuple[Kind, ...] = get_args(Kind)
Status = Literal["waiting", "claimed", "in_review", "done", "failed"]
LEASE = timedelta(minutes=30)
MAX_BATCH = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    subject_id        TEXT,
    status            TEXT NOT NULL
                      CHECK (status IN ('waiting', 'claimed', 'in_review', 'done', 'failed')),
    brief             TEXT,
    state             TEXT NOT NULL DEFAULT '{}',
    findings          TEXT NOT NULL DEFAULT '[]',
    failures          INTEGER NOT NULL DEFAULT 0,
    releases          INTEGER NOT NULL DEFAULT 0,
    -- Unused. Archives exported since v0.8.4 carry it, and a restore refuses
    -- a column the table lacks.
    excluded_claimant TEXT,
    requested_by      TEXT,
    claimed_by        TEXT,
    expires_at        TEXT,
    submitted_by      TEXT,
    release_reason    TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    finished_at       TEXT,
    error             TEXT,
    result            TEXT
);
CREATE INDEX IF NOT EXISTS agent_tasks_open
    ON agent_tasks (kind, created_at) WHERE finished_at IS NULL;
CREATE INDEX IF NOT EXISTS agent_tasks_subject ON agent_tasks (subject_id);
"""

_state = TypeAdapter(dict[str, JsonValue])


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


class Finding(BaseModel):
    """One reason a submission was refused, for the agent to fix."""

    #: Which check refused it: `grounding`, `shape`, `exposure`,
    #: `conformance`, `labels`, ...
    check: str
    #: Where in the result the problem is, when the check can say.
    where: str | None = None
    problem: str


_findings = TypeAdapter(list[Finding])


class Task(BaseModel):
    id: str
    kind: Kind
    #: The documentation run or plan the task completes, when there is one.
    subject_id: str | None
    status: Status
    #: What the agent is given; None until the first claim prepares it.
    brief: dict[str, JsonValue] | None
    #: What the server keeps between calls: what the agent read, attempts.
    state: dict[str, JsonValue]
    #: The last refused submission's findings.
    findings: list[Finding]
    #: How many submissions were refused.
    failures: int
    #: How often a claim ran out or an agent gave the task back.
    releases: int
    #: Who asked for the work, when someone did; they may follow it.
    requested_by: str | None
    claimed_by: str | None
    expires_at: str | None
    submitted_by: str | None
    release_reason: str | None
    created_at: str
    updated_at: str
    finished_at: str | None
    error: str | None
    #: What the finished work produced, such as the draft it created.
    result: dict[str, JsonValue] | None


class View(BaseModel):
    """A task as an operator sees it beside the run, plan or queue it serves."""

    id: str
    kind: Kind
    status: Status
    claimed_by: str | None
    expires_at: str | None
    failures: int
    releases: int = 0
    findings: list[Finding]
    release_reason: str | None
    updated_at: str
    error: str | None
    result: dict[str, JsonValue] | None = None


def _task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        kind=row["kind"],
        subject_id=row["subject_id"],
        status=row["status"],
        brief=None if row["brief"] is None else _state.validate_json(row["brief"]),
        state=_state.validate_json(row["state"]),
        findings=_findings.validate_json(row["findings"]),
        failures=row["failures"],
        releases=row["releases"],
        requested_by=row["requested_by"],
        claimed_by=row["claimed_by"],
        expires_at=row["expires_at"],
        submitted_by=row["submitted_by"],
        release_reason=row["release_reason"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
        error=row["error"],
        result=None if row["result"] is None else _state.validate_json(row["result"]),
    )


def view(task: Task) -> View:
    return current(View.model_validate(task.model_dump(include=set(View.model_fields))))


def current(stored: View, *, now: str | None = None) -> View:
    """`stored` as it stands now: a claim whose lease ran out reads as
    waiting, since the next claim frees it."""
    if stored.status != "claimed" or (stored.expires_at or "") > (
        now or timestamps.now()
    ):
        return stored
    return stored.model_copy(
        update={"status": "waiting", "claimed_by": None, "expires_at": None}
    )


#: Prefer the open writer over a completed review that returned it for changes.
VIEW_SQL = (
    "(SELECT json_object('id', t.id, 'kind', t.kind, 'status', t.status, "
    "'claimed_by', t.claimed_by, 'expires_at', t.expires_at, "
    "'failures', t.failures, 'releases', t.releases, "
    "'findings', json(t.findings), "
    "'release_reason', t.release_reason, 'updated_at', t.updated_at, "
    "'error', t.error, 'result', json(t.result)) FROM agent_tasks AS t WHERE t.subject_id = {subject} "
    "ORDER BY t.finished_at IS NULL DESC, t.created_at DESC, t.rowid DESC LIMIT 1)"
)


def parse_view(text: str | None) -> View | None:
    return None if text is None else current(View.model_validate_json(text))


def create(
    conn: sqlite3.Connection,
    kind: Kind,
    *,
    subject_id: str | None,
    state: dict[str, JsonValue],
    brief: dict[str, JsonValue] | None = None,
    requested_by: str | None = None,
) -> str:
    """Queue a task."""
    task_id = "agt_" + uuid.uuid4().hex[:16]
    now = timestamps.now()
    with store.transaction(conn):
        conn.execute(
            "INSERT INTO agent_tasks (id, kind, subject_id, status, brief, state, "
            "requested_by, created_at, updated_at) "
            "VALUES (?, ?, ?, 'waiting', ?, ?, ?, ?, ?)",
            (
                task_id,
                kind,
                subject_id,
                None if brief is None else json.dumps(brief),
                json.dumps(state),
                requested_by,
                now,
                now,
            ),
        )
    return task_id


def get(conn: sqlite3.Connection, task_id: str) -> Task | None:
    row = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
    return None if row is None else _task(row)


def latest_for(conn: sqlite3.Connection, subject_id: str) -> Task | None:
    """The newest task serving `subject_id`: a run's review task once its
    writing task is in review."""
    row = conn.execute(
        "SELECT * FROM agent_tasks WHERE subject_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (subject_id,),
    ).fetchone()
    return None if row is None else _task(row)


def open_tasks(conn: sqlite3.Connection, kind: Kind) -> list[Task]:
    return [
        _task(row)
        for row in conn.execute(
            "SELECT * FROM agent_tasks WHERE kind = ? AND finished_at IS NULL "
            "ORDER BY created_at, rowid",
            (kind,),
        )
    ]


def open_subjects(conn: sqlite3.Connection) -> set[str]:
    """Runs and plans an unfinished task still serves; a restart must not
    fail them, since their work happens outside this process."""
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT subject_id FROM agent_tasks "
            "WHERE finished_at IS NULL AND subject_id IS NOT NULL"
        )
    }


@dataclass(frozen=True)
class Claimed:
    tasks: list[Task]
    #: Ids of tasks the claimant already held, whose lease was extended.
    renewed: list[str]
    expires_at: str
    #: Tasks of any kind failed because their claims ran out too often; their
    #: kinds close what they served.
    given_up: list[Task]


def claim(
    conn: sqlite3.Connection,
    kind: Kind,
    *,
    claimant: str,
    limit: int,
    now: datetime,
    release_retries: int,
    task_id: str | None = None,
) -> Claimed:
    """Lease up to `limit` waiting tasks of `kind` to `claimant`, oldest
    first, and extend the lease on those of that kind it already holds.
    With a task ID, only that task of this kind participates. An expired
    claim is counted first: the task waits again, or fails
    once its claims ran out or were given back more than `release_retries`
    further times."""
    stamp = timestamps.of(now)
    expires = timestamps.of(now + LEASE)
    target = " AND id = ?" if task_id is not None else ""
    target_args = (task_id,) if task_id is not None else ()
    expiry_scope = " AND kind = ? AND id = ?" if task_id is not None else ""
    expiry_args = (kind, task_id) if task_id is not None else ()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute(
            "SELECT id, claimed_by, releases FROM agent_tasks "
            "WHERE status = 'claimed' AND expires_at <= ?" + expiry_scope,
            (stamp, *expiry_args),
        ).fetchall()
        failed: list[str] = []
        for row in expired:
            reason = f"the claim by {row['claimed_by']} ran out"
            if _released(
                conn,
                str(row["id"]),
                int(row["releases"]),
                reason,
                stamp,
                release_retries,
            ):
                failed.append(str(row["id"]))
        renewed = [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM agent_tasks WHERE status = 'claimed' "
                "AND kind = ? AND claimed_by = ?"
                + target
                + " ORDER BY created_at, rowid",
                (kind, claimant, *target_args),
            )
        ]
        conn.execute(
            "UPDATE agent_tasks SET expires_at = ? "
            "WHERE status = 'claimed' AND kind = ? AND claimed_by = ?" + target,
            (expires, kind, claimant, *target_args),
        )
        ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM agent_tasks WHERE status = 'waiting' AND kind = ?"
                + target
                + " ORDER BY created_at, rowid LIMIT ?",
                (kind, *target_args, limit),
            )
        ]
        conn.executemany(
            "UPDATE agent_tasks SET status = 'claimed', claimed_by = ?, "
            "expires_at = ?, updated_at = ? WHERE id = ?",
            [(claimant, expires, stamp, task_id) for task_id in ids],
        )
    return Claimed(
        tasks=[task for task_id in ids if (task := get(conn, task_id)) is not None],
        renewed=renewed,
        expires_at=expires,
        given_up=[
            task for task_id in failed if (task := get(conn, task_id)) is not None
        ],
    )


def _released(
    conn: sqlite3.Connection,
    task_id: str,
    releases: int,
    reason: str,
    stamp: str,
    retries: int,
) -> bool:
    """Count one ended claim. Returns whether the task failed for it."""
    releases += 1
    if releases > retries:
        conn.execute(
            "UPDATE agent_tasks SET status = 'failed', claimed_by = NULL, "
            "expires_at = NULL, releases = ?, release_reason = ?, error = ?, "
            "finished_at = ?, updated_at = ? WHERE id = ?",
            (
                releases,
                reason,
                f"Given up: {reason}, and the task was claimed "
                f"{releases} time{'s' if releases != 1 else ''} without a result.",
                stamp,
                stamp,
                task_id,
            ),
        )
        return True
    conn.execute(
        "UPDATE agent_tasks SET status = 'waiting', claimed_by = NULL, "
        "expires_at = NULL, releases = ?, release_reason = ?, updated_at = ? "
        "WHERE id = ?",
        (releases, reason, stamp, task_id),
    )
    return False


def give_back(
    conn: sqlite3.Connection, task: Task, reason: str, *, retries: int
) -> Task:
    """Return a held task to the pool with the agent's reason; past
    `retries` further give-backs it fails instead."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current_task = get(conn, task.id)
        if (
            current_task is None
            or current_task.status != "claimed"
            or current_task.claimed_by != task.claimed_by
            or current_task.releases != task.releases
        ):
            raise NotHeld(f"agent task '{task.id}' is no longer claimed by you")
        _released(
            conn, task.id, current_task.releases, reason, timestamps.now(), retries
        )
    released = get(conn, task.id)
    assert released is not None
    return released


class NotHeld(PermissionError):
    pass


def held(conn: sqlite3.Connection, task_id: str, claimant: str) -> Task:
    """The task, if `claimant` holds an unexpired claim on it."""
    task = get(conn, task_id)
    if task is None:
        raise ValueError(f"agent task '{task_id}' does not exist")
    if (
        task.status != "claimed"
        or task.claimed_by != claimant
        or (task.expires_at or "") <= timestamps.now()
    ):
        raise NotHeld(
            f"agent task '{task_id}' is not claimed by you; claim it with "
            "claim_agent_task first"
        )
    return task


def save(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    brief: dict[str, JsonValue] | None = None,
    state: dict[str, JsonValue] | None = None,
    findings: list[Finding] | None = None,
    failures: int | None = None,
    submitted_by: str | None = None,
) -> None:
    """Record what a call changed on an unfinished task."""
    conn.execute(
        "UPDATE agent_tasks SET brief = COALESCE(?, brief), "
        "state = COALESCE(?, state), findings = COALESCE(?, findings), "
        "failures = COALESCE(?, failures), "
        "submitted_by = COALESCE(?, submitted_by), updated_at = ? "
        "WHERE id = ? AND finished_at IS NULL",
        (
            None if brief is None else json.dumps(brief),
            None if state is None else json.dumps(state),
            None if findings is None else _findings.dump_json(findings).decode(),
            failures,
            submitted_by,
            timestamps.now(),
            task_id,
        ),
    )
    conn.commit()


def set_status(
    conn: sqlite3.Connection,
    task_id: str,
    status: Literal["waiting", "in_review"],
    *,
    release_reason: str | None = None,
) -> None:
    """Hand a task back to the pool for the server's own reason, or hold it
    while its result is reviewed; either ends the claim without counting
    toward its releases."""
    conn.execute(
        "UPDATE agent_tasks SET status = ?, claimed_by = NULL, expires_at = NULL, "
        "release_reason = ?, updated_at = ? WHERE id = ? AND finished_at IS NULL",
        (status, release_reason, timestamps.now(), task_id),
    )
    conn.commit()


def finish(
    conn: sqlite3.Connection,
    task_id: str,
    status: Literal["done", "failed"],
    *,
    error: str | None = None,
    result: dict[str, JsonValue] | None = None,
) -> None:
    now = timestamps.now()
    conn.execute(
        "UPDATE agent_tasks SET status = ?, claimed_by = NULL, expires_at = NULL, "
        "error = ?, result = ?, finished_at = ?, updated_at = ? "
        "WHERE id = ? AND finished_at IS NULL",
        (
            status,
            error,
            None if result is None else json.dumps(result),
            now,
            now,
            task_id,
        ),
    )
    conn.commit()


def refusal_retries() -> int:
    """Refused submissions an agent may follow with another, for kinds whose
    internal run makes one model call and so has no retry count of its own."""
    from . import product_settings

    return product_settings.get(
        product_settings.AutomationSettings
    ).task_refusal_retries


def retries_left(task: Task) -> int:
    """Submissions a kind counting on `refusal_retries` still takes after
    refusing this one; at 0 it closes what the task served."""
    return max(0, refusal_retries() - task.failures)


def release_retries() -> int:
    from . import product_settings

    return product_settings.get(
        product_settings.AutomationSettings
    ).task_release_retries


class Submitted(BaseModel):
    """What came of a submission, as the agent is told."""

    task_id: str
    #: `accepted`: done. `refused`: fix the findings and submit again while
    #: `retries_left` lasts. `in_review`: an agent reviews it next.
    #: `failed`: the task is closed and nothing was kept.
    status: Literal["accepted", "refused", "in_review", "failed"]
    findings: list[Finding] = []
    retries_left: int = 0
    message: str


#: The calls an agent makes, named in every brief.
PROTOCOL = (
    "You are doing work this server would otherwise give its own model. The "
    "brief's `instructions` are that model's system prompt and `input` its "
    "first message; follow them exactly. They name tools in the model's "
    "terms. Call a read tool with read_for_agent_task(task_id, tool, "
    "arguments): only those reads count as read for this task. Report a "
    "knowledge gap with report_knowledge_gap. Hand in the result, shaped as "
    "`result_schema`, with submit_agent_task(task_id, result): that is the "
    "final tool call the instructions name. A refused submission returns "
    "findings; fix them and submit again. Give the task back with "
    "release_agent_task when you cannot finish it."
)


class ReadResult(TypedDict):
    #: The result exactly as the internal model would see it, truncated
    #: where it would be.
    content: str
    error: bool


@dataclass(frozen=True)
class Handler:
    """How one kind of task plugs into the queue."""

    #: Check and keep a held task's result: (task, claimant, result).
    submit: Callable[[Task, str, dict[str, JsonValue]], Submitted]
    #: Ready a just-claimed task, such as building its brief on the first
    #: claim; None when the work closed instead. Without one the task is
    #: handed out as queued.
    prepare: Callable[[Task, str], Task | None] | None = None
    #: Run one of the brief's `read_tools`: (task, tool, arguments). Kinds
    #: without one carry their whole input in the brief.
    read: Callable[[Task, str, dict[str, JsonValue]], ReadResult] | None = None
    #: Queue up to n tasks of due work when an agent asks for some, for kinds
    #: whose work nobody requests.
    queue: Callable[[int], object] | None = None
    #: Close what a task served once it failed because its claims ran out or
    #: were given back too often: (task, reason). Without one the failed
    #: task is the whole outcome, followed by whoever queued it.
    give_up: Callable[[Task, str], None] | None = None


_json: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


def structured_brief(
    *, instructions: str, input: str, result: str, schema: type[BaseModel]
) -> dict[str, JsonValue]:
    """The brief of a kind whose internal run is one structured model call:
    its system prompt, its prompt and the output type it would return."""
    return {
        "protocol": PROTOCOL,
        "instructions": instructions,
        "input": input,
        "read_tools": [],
        "result": result,
        "result_schema": _json.validate_python(schema.model_json_schema()),
    }


def refused(
    conn: sqlite3.Connection,
    task: Task,
    findings: list[Finding],
    retries_left: int,
    *,
    state: dict[str, JsonValue] | None = None,
) -> Submitted:
    """Keep nothing from a submission and tell the agent why."""
    save(conn, task.id, state=state, findings=findings, failures=task.failures + 1)
    return Submitted(
        task_id=task.id,
        status="refused",
        findings=findings,
        retries_left=retries_left,
        message="Not kept. Fix the findings and submit again.",
    )


def closed(
    conn: sqlite3.Connection,
    task: Task,
    message: str,
    *,
    failed: bool = False,
    findings: Sequence[Finding] = (),
    result: dict[str, JsonValue] | None = None,
) -> Submitted:
    """Finish a task: its work was kept, or it failed with `message`."""
    finish(
        conn,
        task.id,
        "failed" if failed else "done",
        error=message if failed else None,
        result=result,
    )
    return Submitted(
        task_id=task.id,
        status="failed" if failed else "accepted",
        findings=list(findings),
        message=message,
    )
