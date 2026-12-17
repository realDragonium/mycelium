"""External agents doing an action's model work through the task queue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from audience_corpus import (
    SECRET,
    _bearer,
    _corpus,
    client,  # noqa: F401 — fixture
)
from mycelium import (
    agent_tasks,
    doc_runs,
    docs_store,
    prompt_store,
    store,
    timestamps,
)
from mycelium.docgen import loop
from mycelium.docgen.schema import ReviewCheck, ReviewRecord
from settings_helpers import assume_configured_models


@pytest.fixture(autouse=True)
def _configured_models(monkeypatch):
    assume_configured_models(monkeypatch)


NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def drafts(tmp_path):
    conn = docs_store.connect(tmp_path / "mycelium-drafts.db")
    docs_store.migrate(conn)
    yield conn
    conn.close()


def _queue(conn) -> str:
    return agent_tasks.create(conn, "documentation", subject_id=None, state={})


def _claim(
    conn,
    claimant: str,
    limit: int,
    now,
    retries: int = 2,
    *,
    task_id: str | None = None,
):
    return agent_tasks.claim(
        conn,
        "documentation",
        claimant=claimant,
        limit=limit,
        now=now,
        release_retries=retries,
        task_id=task_id,
    )


def test_a_lease_renews_on_claim_and_expires_back_to_the_queue(drafts):
    first, second = _queue(drafts), _queue(drafts)

    claimed = _claim(drafts, "a", 1, NOW)
    assert ([t.id for t in claimed.tasks], claimed.renewed) == ([first], [])
    later = NOW + timedelta(minutes=20)
    claimed = _claim(drafts, "a", 0, later)
    assert (claimed.tasks, claimed.renewed) == ([], [first])
    assert claimed.expires_at == timestamps.of(later + agent_tasks.LEASE)

    claimed = _claim(drafts, "b", 5, later + timedelta(hours=1))
    assert [t.id for t in claimed.tasks] == [first, second]
    assert claimed.tasks[0].releases == 1
    assert claimed.tasks[0].release_reason == "the claim by a ran out"


def test_claim_by_id_leaves_other_work_and_leases_alone(drafts):
    first, older, wanted = _queue(drafts), _queue(drafts), _queue(drafts)
    original = _claim(drafts, "a", 1, NOW)
    later = NOW + timedelta(minutes=5)
    chosen = _claim(drafts, "a", 5, later, task_id=wanted)
    assert [task.id for task in chosen.tasks] == [wanted]
    assert chosen.renewed == []
    assert agent_tasks.get(drafts, first).expires_at == original.expires_at
    assert not _claim(drafts, "b", 1, later, task_id=wanted).tasks
    assert not _claim(drafts, "b", 1, later, task_id="unknown").tasks
    assert _claim(drafts, "a", 0, later, task_id=wanted).renewed == [wanted]
    assert [t.id for t in _claim(drafts, "b", 1, later).tasks] == [older]


def test_claim_by_id_only_counts_expiry_for_the_requested_kind_and_id(drafts):
    first, second = _queue(drafts), _queue(drafts)
    _claim(drafts, "a", 2, NOW)
    expired = NOW + agent_tasks.LEASE
    wrong_kind = agent_tasks.claim(
        drafts,
        "document_review",
        claimant="b",
        limit=1,
        now=expired,
        release_retries=0,
        task_id=second,
    )
    assert not wrong_kind.tasks and not wrong_kind.given_up
    claimed = _claim(drafts, "b", 1, expired, task_id=second)
    assert [(t.id, t.releases) for t in claimed.tasks] == [(second, 1)]
    assert agent_tasks.get(drafts, first).releases == 0
    failed = _claim(drafts, "b", 1, expired, retries=0, task_id=first)
    assert [t.id for t in failed.given_up] == [first]
    assert not _claim(drafts, "a", 1, expired, task_id=first).tasks


def test_a_task_fails_once_its_claims_ran_out_past_the_limit(drafts):
    task = _queue(drafts)
    _claim(drafts, "a", 1, NOW, retries=1)
    later = NOW + agent_tasks.LEASE
    assert [t.id for t in _claim(drafts, "b", 1, later, retries=1).tasks] == [task]

    claimed = _claim(drafts, "c", 1, later + agent_tasks.LEASE, retries=1)

    assert claimed.tasks == []
    [failed] = claimed.given_up
    assert (failed.id, failed.status, failed.releases) == (task, "failed", 2)
    assert failed.error is not None and "the claim by b ran out" in failed.error


def test_giving_a_task_back_counts_toward_the_same_limit(drafts):
    _queue(drafts)
    [held] = _claim(drafts, "a", 1, NOW, retries=1).tasks
    waiting = agent_tasks.give_back(drafts, held, "out of time", retries=1)
    assert (waiting.status, waiting.release_reason) == ("waiting", "out of time")

    [again] = _claim(drafts, "b", 1, NOW, retries=1).tasks
    assert again.release_reason == "out of time"
    failed = agent_tasks.give_back(drafts, again, "still stuck", retries=1)

    assert (failed.status, failed.finished_at is not None) == ("failed", True)
    assert _claim(drafts, "c", 1, NOW, retries=1).tasks == []


# --- documentation over HTTP ---------------------------------------------------


def _select_agent(http, admin, action: str, **extra) -> None:
    current = http.get("/api/model-settings", headers=admin).json()
    selected = next(a for a in current["actions"] if a["action"] == action)
    body = {
        key: selected[key]
        for key in (
            "provider",
            "claude_model",
            "openai_model",
            "claude_reasoning_effort",
            "openai_reasoning_effort",
            "revision",
        )
    }
    r = http.patch(
        f"/api/model-settings/{action}",
        headers=admin,
        json={**body, "external_agent": True, **extra},
    )
    assert r.status_code == 200, r.text


def _external_documentation(http, admin, monkeypatch, *, review="server"):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    for slot, text in (
        ("guidance", "Write for integrators."),
        ("how-to", "# {Task}\n\n1. {Step}\n"),
        ("audience", "external-technical"),
    ):
        prompt_store.save(
            prompt_store.connection(),
            type="guideline-set",
            name=f"kb-authoring/{slot}",
            text=text,
        )
    _select_agent(http, admin, "docgen", agent_review=review)


def _request(http, writer) -> dict:
    r = http.post(
        "/request-documentation",
        headers=writer,
        json={
            "prompt": "Explain workspace exports",
            "guideline_set": "kb-authoring",
            "document_type": "how-to",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _call(http, headers, name: str, **body) -> dict:
    r = http.post(f"/{name.replace('_', '-')}", headers=headers, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _passing(*_args) -> ReviewRecord:
    passed = ReviewCheck(status="pass", findings=[])
    return ReviewRecord(exposure=passed, conformance=passed, attempts=1, passed=True)


def _document(public: str) -> dict:
    return {
        "title": "Export a workspace",
        "body": "# Export a workspace\n\nA workspace export downloads as a CSV file.",
        "statement_ids": [public],
    }


def test_repeat_document_request_returns_one_external_task(client, monkeypatch):  # noqa: F811
    admin = _bearer("admin")
    _external_documentation(client, admin, monkeypatch, review="agent")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    body = {
        "prompt": "Explain exports",
        "guideline_set": "kb-authoring",
        "document_type": "how-to",
        "request_id": "one",
    }
    initial = _call(client, admin, "request_documentation", **body)
    repeated = client.post("/api/documentation/runs", headers=admin, json=body)
    assert repeated.json()["id"] == initial["id"]
    assert repeated.json()["agent_task"]["id"] == initial["agent_task"]["id"]
    assert initial["provider"] == "agent"
    conflict = client.post(
        "/api/documentation/runs",
        headers=admin,
        json={**body, "prompt": "A different guide"},
    )
    assert conflict.status_code == 409


def test_retry_uses_external_writer_after_switching_from_api(client, monkeypatch):  # noqa: F811
    from mycelium import runtime

    admin = _bearer("admin")
    _external_documentation(client, admin, monkeypatch, review="agent")
    conn = runtime.drafts_db()
    run = docs_store.create_run(
        conn,
        prompt="Explain exports",
        guideline_set="kb-authoring",
        document_type="how-to",
        created_by=None,
        provider="claude",
    )
    docs_store.finish_run(conn, run, outcome="failed", error="Interrupted")
    retry = _call(client, admin, "retry_documentation", run_id=run)
    assert retry["provider"] == "agent" and retry["agent_task"]["status"] == "waiting"


def test_an_external_agent_writes_inside_the_audience_and_its_gates(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    public, hidden, _entity = _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch)
    writer = _bearer("writer")

    run = _request(client, writer)
    assert run["status"] == "waiting_for_agent"
    assert run["agent_task"]["status"] == "waiting"

    refused = client.post(
        "/claim-agent-task", headers=_bearer("drafter"), json={"kind": "documentation"}
    )
    assert refused.status_code == 403

    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    assert task["subject_id"] == run["id"]
    assert task["brief"]["audience"]["id"] == "external-technical"
    profile = task["brief"]["profile"]
    assert profile["name"] == "kb-authoring"
    assert profile["guidance"] == "Write for integrators."
    assert [t["name"] for t in profile["templates"]] == ["how-to"]
    assert profile["audience"]["description"].startswith("Developers")
    assert profile["maintenance"] == "manual"
    assert SECRET not in str(task["brief"])

    read = _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=task["id"],
        tool="get_statements",
        arguments={"ids": [public, hidden]},
    )
    assert public in read["content"] and SECRET not in read["content"]

    reads = {tool["name"]: tool for tool in task["brief"]["read_tools"]}
    assert "preview_flow" in reads
    assert "system" not in reads["search_statements"]["input_schema"]["properties"]
    flow = _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=task["id"],
        tool="preview_flow",
        arguments={"start": public, "stop": [hidden]},
    )
    assert flow["error"] is False
    assert public in flow["content"] and SECRET not in flow["content"]
    assert f'"missing": ["{hidden}"]' in flow["content"]

    leaked = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={**_document(public), "statement_ids": [public, hidden]},
    )
    assert leaked["status"] == "refused"
    assert "outside this run's audience" in leaked["findings"][0]["problem"]

    monkeypatch.setattr(loop, "_review", _passing)
    saved = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=_document(public),
    )
    assert saved["status"] == "accepted"
    done = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert done["outcome"] == "document_written"
    assert done["agent_task"]["status"] == "done"


def test_a_document_collision_fails_both_the_submission_and_the_run(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    public, _, _ = _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch)
    monkeypatch.setattr(loop, "_review", _passing)
    writer = _bearer("writer")
    from mycelium import runtime

    conn = runtime.drafts_db()
    original = docs_store.upsert_document(
        conn,
        slug="export-a-workspace",
        title="Export a workspace",
        body="Original",
        guideline_set="kb-authoring",
        document_type="how-to",
    )
    run = _request(client, writer)
    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=task["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    response = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=_document(public),
    )
    done = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert (
        response["status"]
        == done["outcome"]
        == done["agent_task"]["status"]
        == "failed"
    )
    assert "replace a stored body" in done["error"]
    assert docs_store.get_document(conn, original)["body"] == "Original"


def test_an_agent_reviews_a_document_and_its_refusal_returns_findings(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    public, _hidden, _entity = _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch, review="agent")
    writer, reviewer = _bearer("writer"), _bearer("writer")
    run = _request(client, writer)
    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=task["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    held = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=_document(public),
    )
    assert held["status"] == "in_review"

    [review] = _call(client, reviewer, "claim_agent_task", kind="document_review")[
        "tasks"
    ]
    assert review["brief"]["profile"]["guidance"] == "Write for integrators."
    assert review["brief"]["profile"]["audience"]["id"] == "external-technical"
    failing = {
        "exposure": {"status": "pass", "findings": []},
        "conformance": {
            "status": "fail",
            "findings": [{"where": "Steps", "problem": "No numbered steps."}],
        },
    }
    outcome = _call(
        client, reviewer, "submit_agent_task", task_id=review["id"], result=failing
    )
    assert outcome["status"] == "accepted"
    assert outcome["findings"][0]["check"] == "conformance"

    returned = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert returned["agent_task"]["id"] == task["id"]
    [again] = _call(
        client,
        writer,
        "claim_agent_task",
        kind="documentation",
        task_id=returned["agent_task"]["id"],
    )["tasks"]
    assert again["id"] == task["id"]
    assert again["findings"][0]["problem"] == "No numbered steps."
    current = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert current["status"] == "waiting_for_agent"


def _export_steps(http, admin) -> list[str]:
    """Three public statements in a chain, the first also failing into an
    internal one."""
    ids: list[str] = []
    following: list[dict[str, str]] = []
    for text in (
        "The workspace export is ready to download.",
        "The workspace export is queued.",
        "A member requests a workspace export.",
    ):
        r = http.post(
            "/upsert-statement",
            headers=admin,
            json={
                "kind": "event",
                "text": text,
                "links": following,
                "allow_phrasing_violations": True,
            },
        )
        assert r.status_code == 200, r.text
        ids.append(str(r.json()["statement_id"]))
        r = http.put(
            f"/api/statements/{ids[-1]}/audiences",
            headers=admin,
            json={"audiences": ["external-technical"], "reason": "public"},
        )
        assert r.status_code == 200, r.text
        following = [{"to_id": ids[-1], "link_type": "proceeds"}]
    return ids[::-1]


_PASSING_REVIEW = {
    "exposure": {"status": "pass", "findings": []},
    "conformance": {"status": "pass", "findings": []},
}


def test_an_agents_flows_and_links_are_held_for_review_stored_and_replaced(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    public, hidden, entity = _corpus(client, admin)
    requested, queued, ready = _export_steps(client, admin)
    _external_documentation(client, admin, monkeypatch, review="agent")
    writer, reviewer = _bearer("writer"), _bearer("writer")
    run = _request(client, writer)
    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    assert "flows" in task["brief"]["result_schema"]["properties"]
    flow = {
        "name": "request-to-download",
        "title": "From request to download",
        "start": requested,
        "stop": [],
    }
    body = (
        "# Export a workspace\n\nA [[Workspace Export]] downloads as a CSV file, "
        "unlike a [[Ledgr]].\n\n```flow\nrequest-to-download\n```\n"
    )
    document = {"title": "Export a workspace", "body": body, "statement_ids": [queued]}

    refused = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={
            **document,
            "flows": [
                {**flow, "stop": [hidden]},
                {**flow, "name": "unplaced", "start": hidden},
            ],
        },
    )
    assert (refused["status"], refused["retries_left"]) == ("refused", 3)
    [finding] = refused["findings"]
    assert f"has a stop, {hidden}, that does not exist" in finding["problem"]
    assert f"flow 'unplaced' has a start, {hidden}," in finding["problem"]
    assert "flow 'unplaced' is never placed" in finding["problem"]
    assert SECRET not in str(refused)

    held = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={**document, "flows": [flow]},
    )
    assert held["status"] == "in_review"
    assert "[[Ledgr]]" in held["message"]
    [review] = _call(client, reviewer, "claim_agent_task", kind="document_review")[
        "tasks"
    ]
    shown = review["brief"]["input"]
    assert '- `request-to-download`: "From request to download"' in shown
    assert "  2. The workspace export is queued. (event)" in shown
    assert "permitted body syntax" in review["brief"]["instructions"]
    _call(
        client,
        reviewer,
        "submit_agent_task",
        task_id=review["id"],
        result=_PASSING_REVIEW,
    )

    done = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert done["outcome"] == "document_written"
    assert done["summary"]["unmatched_concept_links"] == ["Ledgr"]
    saved = _call(
        client, writer, "get_generated_document", document_id=done["document_id"]
    )
    assert saved["concept_links"] == [{"name": "Workspace Export", "entity_id": entity}]
    [stored] = saved["flows"]
    assert {key: stored[key] for key in flow} == flow
    assert stored["drawing"]["statement_ids"] == [requested, queued, ready]
    # The writer cited one statement; the drawing's are cited with it.
    assert saved["statement_ids"] == [queued, requested, ready]

    _call(
        client,
        writer,
        "revise_document",
        document_id=saved["id"],
        expected_revision=1,
        prompt="Say it in one paragraph, without the flow.",
    )
    [revision] = _call(client, writer, "claim_agent_task", kind="documentation")[
        "tasks"
    ]
    brief = revision["brief"]["input"]
    assert "CURRENT FLOWS" in brief and '"name": "request-to-download"' in brief
    assert f"  1. [{requested}] A member requests a workspace export." in brief
    _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=revision["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    _call(
        client,
        writer,
        "submit_agent_task",
        task_id=revision["id"],
        result={
            "title": "Export a workspace",
            "body": "# Export a workspace\n\nIt downloads as a CSV file.",
            "statement_ids": [public],
        },
    )
    [second] = _call(client, reviewer, "claim_agent_task", kind="document_review")[
        "tasks"
    ]
    assert "PLACED FLOWS" not in second["brief"]["input"]
    _call(
        client,
        reviewer,
        "submit_agent_task",
        task_id=second["id"],
        result=_PASSING_REVIEW,
    )
    revised = _call(client, writer, "get_generated_document", document_id=saved["id"])
    assert (revised["current_revision"], revised["flows"]) == (2, [])
    assert revised["concept_links"] == []
    first = _call(
        client, writer, "get_document_revision", document_id=saved["id"], revision=1
    )
    assert [kept["name"] for kept in first["flows"]] == ["request-to-download"]


def test_the_account_that_wrote_a_document_may_review_it(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    public, _hidden, _entity = _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch, review="agent")
    agent = _bearer("writer")
    run = _request(client, agent)
    [task] = _call(client, agent, "claim_agent_task", kind="documentation")["tasks"]
    _call(
        client,
        agent,
        "read_for_agent_task",
        task_id=task["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    _call(
        client, agent, "submit_agent_task", task_id=task["id"], result=_document(public)
    )

    [review] = _call(client, agent, "claim_agent_task", kind="document_review")["tasks"]
    _call(
        client, agent, "submit_agent_task", task_id=review["id"], result=_PASSING_REVIEW
    )

    done = _call(client, agent, "get_documentation_run", run_id=run["id"])
    assert done["outcome"] == "document_written"


_FAILING_REVIEW = {
    "exposure": {"status": "pass", "findings": []},
    "conformance": {
        "status": "fail",
        "findings": [{"where": "Steps", "problem": "No numbered steps."}],
    },
}


def test_a_writer_sent_back_receives_its_last_document_and_flows_to_revise(
    client,  # noqa: F811
    monkeypatch,
):
    admin = _bearer("admin")
    _public, hidden, entity = _corpus(client, admin)
    requested, queued, _ready = _export_steps(client, admin)
    _external_documentation(client, admin, monkeypatch, review="agent")
    writer, reviewer = _bearer("writer"), _bearer("writer")
    run = _request(client, writer)
    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    opening = task["brief"]["input"]
    assert "YOUR LAST SUBMISSION CAME BACK" not in opening
    flow = {
        "name": "request-to-download",
        "title": "From request to download",
        "start": requested,
        "stop": [],
    }
    body = (
        "# Export a workspace\n\nA [[Workspace Export]] downloads as a CSV file."
        "\n\n```flow\nrequest-to-download\n```\n"
    )
    document = {"title": "Export a workspace", "body": body, "statement_ids": [queued]}

    # Refused before review: the flow could not be drawn, so only its
    # definition comes back.
    _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={**document, "flows": [{**flow, "stop": [hidden]}]},
    )
    # Whoever takes the task up next reads the refused document in its brief.
    _call(
        client, writer, "release_agent_task", task_id=task["id"], reason="Handing over."
    )
    [refused] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    returned = refused["brief"]["input"]
    assert returned.startswith(opening)
    assert "YOUR LAST SUBMISSION CAME BACK. Revise the text below" in returned
    assert f"- grounding: its flows cannot be stored: flow '{flow['name']}'" in returned
    assert "A [[Workspace Export]] downloads as a CSV file." in returned
    assert f'"start": "{requested}", "stop": ["{hidden}"]' in returned
    assert f"  1. [{requested}]" not in returned
    assert returned.rstrip().endswith(f"cite others where the text changes:\n{queued}")
    assert SECRET not in returned

    _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={**document, "flows": [flow]},
    )

    def review() -> None:
        [held] = _call(client, reviewer, "claim_agent_task", kind="document_review")[
            "tasks"
        ]
        _call(
            client,
            reviewer,
            "submit_agent_task",
            task_id=held["id"],
            result=_FAILING_REVIEW,
        )

    review()
    [again] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    returned = again["brief"]["input"]
    # The earlier refusal is replaced, not stacked.
    assert returned.count("YOUR LAST SUBMISSION CAME BACK") == 1
    assert "- conformance: Steps — No numbered steps." in returned
    assert "its flows cannot be stored" not in returned
    assert f"  1. [{requested}] A member requests a workspace export." in returned
    assert "submit the whole document again with its flows" in returned

    # A second refused review ends the run; its draft keeps what the body
    # links and places.
    _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={**document, "flows": [flow]},
    )
    review()
    done = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert done["outcome"] == "nothing_written" and done["draft_body"] == body
    assert done["draft_concept_links"] == [
        {"name": "Workspace Export", "entity_id": entity}
    ]
    assert [kept["name"] for kept in done["draft_flows"]] == ["request-to-download"]


def test_cancellation_stops_recovery_and_respects_the_requester(client, monkeypatch):  # noqa: F811
    from mycelium import document_maintenance

    admin, writer = _bearer("admin"), _bearer("writer")
    _external_documentation(client, admin, monkeypatch)
    prompt_store.save(
        prompt_store.connection(),
        type="guideline-set",
        name="kb-authoring/recovery",
        text="ai",
    )
    run = _request(client, writer)
    other = _request(client, writer)
    denied = client.post(
        "/cancel-documentation-run",
        headers=_bearer("writer"),
        json={"run_id": run["id"]},
    )
    assert denied.status_code == 400
    cancelled = _call(client, writer, "cancel_documentation_run", run_id=run["id"])
    assert cancelled["status"] == "nothing_written"
    assert cancelled["recovery"] == "none"
    assert cancelled["agent_task"]["releases"] == 0
    assert "cancelled" in cancelled["error"]
    assert (
        _call(client, writer, "cancel_documentation_run", run_id=run["id"]) == cancelled
    )
    assert document_maintenance.sweep() == []
    [remaining] = _call(
        client, writer, "claim_agent_task", kind="documentation", limit=5
    )["tasks"]
    assert remaining["subject_id"] == other["id"]
    blocked = client.post(
        "/cancel-documentation-run", headers=admin, json={"run_id": other["id"]}
    )
    assert blocked.status_code == 400
    assert (
        _call(client, writer, "get_documentation_run", run_id=other["id"])[
            "agent_task"
        ]["status"]
        == "claimed"
    )


def test_expired_writer_cannot_save_or_requeue_after_cancellation(client, monkeypatch):  # noqa: F811
    from mycelium import runtime

    admin = _bearer("admin")
    _external_documentation(client, admin, monkeypatch)
    run = _request(client, admin)
    conn = runtime.drafts_db()
    [expired] = _claim(
        conn, "writer", 1, datetime.now(UTC) - 2 * agent_tasks.LEASE
    ).tasks
    _call(client, admin, "cancel_documentation_run", run_id=run["id"])
    with pytest.raises(agent_tasks.NotHeld):
        agent_tasks.give_back(conn, expired, "late release", retries=1)
    with pytest.raises(ValueError, match="already closed"):
        docs_store.upsert_document(
            conn, slug="export", title="Export", body="CSV", run_id=run["id"]
        )
    assert run["id"] not in agent_tasks.open_subjects(conn)


def test_admin_cancels_waiting_review_and_writer_together(client, monkeypatch):  # noqa: F811
    admin, writer = _bearer("admin"), _bearer("writer")
    public, _, _ = _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch, review="agent")
    run = _request(client, writer)
    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    _call(
        client,
        writer,
        "read_for_agent_task",
        task_id=task["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    submitted = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=_document(public),
    )
    assert submitted["status"] == "in_review"
    stopped = _call(client, admin, "cancel_documentation_run", run_id=run["id"])
    assert stopped["document_id"] is None
    assert stopped["agent_task"]["status"] == "failed"
    from mycelium import runtime

    assert run["id"] not in agent_tasks.open_subjects(runtime.drafts_db())


def test_a_run_whose_task_is_given_back_past_the_limit_fails(
    client,  # noqa: F811
    monkeypatch,
):
    from mycelium import product_settings
    from product_settings_helpers import set_product

    admin = _bearer("admin")
    _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch)
    set_product(product_settings.AutomationSettings(task_release_retries=0))
    writer = _bearer("writer")
    run = _request(client, writer)

    [task] = _call(client, writer, "claim_agent_task", kind="documentation")["tasks"]
    released = _call(
        client, writer, "release_agent_task", task_id=task["id"], reason="no time"
    )

    assert released["status"] == "failed"
    failed = _call(client, writer, "get_documentation_run", run_id=run["id"])
    assert failed["status"] == "nothing_written"
    assert "no time" in failed["error"]
    assert failed["agent_task"]["status"] == "failed"
    assert (
        _call(client, writer, "claim_agent_task", kind="documentation")["tasks"] == []
    )


def test_a_waiting_run_survives_a_restart(client, monkeypatch):  # noqa: F811
    from mycelium import runtime

    admin = _bearer("admin")
    _corpus(client, admin)
    _external_documentation(client, admin, monkeypatch)
    run = _request(client, _bearer("writer"))

    assert doc_runs.resume_after_restart(runtime.drafts_db()) == (0, 0)
    current = _call(client, admin, "get_documentation_run", run_id=run["id"])
    assert current["status"] == "waiting_for_agent"


def test_only_documentation_takes_an_agent_review(client):  # noqa: F811
    admin = _bearer("admin")
    with pytest.raises(AssertionError, match="Only documentation has an agent review"):
        _select_agent(client, admin, "audience_labelling", agent_review="agent")


def test_an_external_ask_runs_no_model_and_is_not_offered(client):  # noqa: F811
    import asyncio
    from types import SimpleNamespace

    from mcp.types import ListToolsResult

    from mycelium import auth
    from mycelium.server import mcp, registry

    admin = _bearer("admin")
    _select_agent(client, admin, "ask")

    r = client.post(
        "/ask", headers=_bearer("reader"), json={"question": "How do exports work?"}
    )
    assert r.status_code == 400
    assert "mycelium-research skill" in r.text

    async def listed() -> set[str]:
        async def unfiltered(_ctx):
            tools = ListToolsResult(tools=await mcp.list_tools())
            return tools.model_dump(by_alias=True, mode="json", exclude_none=True)

        result = await registry._RoleFilteredTools()(
            SimpleNamespace(method="tools/list"), unfiltered
        )
        return {t["name"] for t in result["tools"]}

    token = auth.current_principal.set(
        auth.Principal(id="r", name="r", role="reader", type="human")
    )
    try:
        reader = asyncio.run(listed())
    finally:
        auth.current_principal.reset(token)
    assert "ask" not in reader and "search_statements" in reader
    assert "ask" not in asyncio.run(listed())


# --- audience labelling --------------------------------------------------------


def test_an_agent_labels_statements_only_with_audiences_that_exist(client):  # noqa: F811
    from mycelium import runtime

    admin = _bearer("admin")
    public, hidden, _entity = _corpus(client, admin)
    _select_agent(client, admin, "audience_labelling")
    writer = _bearer("writer")

    missing = _call(
        client, writer, "claim_agent_task", kind="audience_labelling", task_id="unknown"
    )
    assert missing["tasks"] == []
    assert not agent_tasks.open_tasks(runtime.drafts_db(), "audience_labelling")

    [task] = _call(client, writer, "claim_agent_task", kind="audience_labelling")[
        "tasks"
    ]
    assert hidden in task["brief"]["input"] and public not in task["brief"]["input"]

    def labels(audience: str) -> dict:
        return {
            "labels": [
                {
                    "statement_id": hidden,
                    "audiences": ["internal-technical", audience],
                    "reason": "Operators run the queue.",
                    "narrowing_reason": "",
                }
            ]
        }

    unknown = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=labels("no-such-audience"),
    )
    assert unknown["status"] == "refused"
    assert unknown["findings"][0]["check"] == "labels"

    applied = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=labels("internal-non-technical"),
    )
    assert applied["status"] == "accepted"
    label = store.audience_labels.get_label(runtime.db(), hidden)
    assert label is not None and "internal-non-technical" in label["audiences"]
    status = client.get("/api/audiences/labelling", headers=admin).json()
    assert status["external_agent"] is True
    assert status["agent_tasks"] == []


# --- ingest, connect and alias discovery ---------------------------------------


def _read(http, headers, task: str, tool: str, **arguments) -> dict:
    return _call(
        http,
        headers,
        "read_for_agent_task",
        task_id=task,
        tool=tool,
        arguments=arguments,
    )


def _reconcile(http, headers, task: str) -> None:
    """The reads ingest's floor asks for: reconcile, then search around."""
    _read(http, headers, task, "search_statements", query="workspace export")
    _read(http, headers, task, "search_statements", query="CSV download")


def _row(candidate: str, classification: str, matched: list[str]) -> dict:
    return {
        "candidate": candidate,
        "classification": classification,
        "matched_against": matched,
        "link_candidates_considered": matched,
        "note": "",
    }


@pytest.mark.parametrize("background", [True, False])
def test_an_agent_ingests_text_through_the_loops_floor(client, background):  # noqa: F811
    import json

    admin = _bearer("admin")
    public, _hidden, _entity = _corpus(client, admin)
    _select_agent(client, admin, "ingest")
    requester, agent = _bearer("writer"), _bearer("writer")

    text = "A workspace export can be scheduled."
    if background:
        request_id = "ing_" + "a" * 32
        queued = _call(
            client, requester, "request_ingestion", text=text, request_id=request_id
        )
        assert queued["status"] == "waiting"
        assert queued == _call(
            client, requester, "request_ingestion", text=text, request_id=request_id
        )
        assert _call(client, _bearer("drafter"), "list_ingestions")["runs"] == []
    else:
        queued = _call(client, requester, "ingest", text=text)
        assert queued["outcome"] == "waiting_for_agent"
    [task] = _call(client, agent, "claim_agent_task", kind="ingest")["tasks"]
    assert task["id"] == queued["agent_task"]
    assert "A workspace export can be scheduled." in task["brief"]["input"]
    assert "emit_draft" not in {t["name"] for t in task["brief"]["read_tools"]}
    emit = {
        "ops": [
            {
                "op": "upsert_statement",
                "payload_json": json.dumps(
                    {
                        "kind": "capability",
                        "text": "a workspace export can be scheduled",
                        "links": [],
                    }
                ),
                "rationale": "new",
                "targets_existing": [public],
            }
        ],
        "ledger": [_row("a workspace export can be scheduled", "new", [public])],
        "flagged": [],
        "skipped_duplicates": [],
    }

    unread = _call(client, agent, "submit_agent_task", task_id=task["id"], result=emit)
    assert unread["status"] == "refused"
    assert unread["findings"][0]["check"] == "floor"

    _reconcile(client, agent, task["id"])
    done = _call(client, agent, "submit_agent_task", task_id=task["id"], result=emit)
    assert done["status"] == "accepted", done
    followed = _call(client, requester, "get_agent_task", task_id=task["id"])
    assert followed["status"] == "done"
    assert followed["result"]["outcome"] == "draft_created"
    if background:
        [run] = _call(client, requester, "list_ingestions")["runs"]
        assert run["status"] == "done"
        assert run["draft_id"] == followed["result"]["draft_id"]
        assert run["summary"]["proposed"] == 1
        assert run["summary"]["compared"] == 1
        assert text not in json.dumps(run)
    draft = client.get(
        f"/api/drafts/{followed['result']['draft_id']}", headers=admin
    ).json()
    assert "a workspace export can be scheduled" in json.dumps(draft)
    stranger = client.post(
        "/get-agent-task", headers=_bearer("drafter"), json={"task_id": task["id"]}
    )
    assert stranger.status_code != 200


def test_an_agent_is_told_when_the_draft_registry_fails(client, monkeypatch):  # noqa: F811
    import json

    from mycelium import server

    admin = _bearer("admin")
    _corpus(client, admin)
    _select_agent(client, admin, "ingest")
    agent = _bearer("writer")
    _call(client, agent, "ingest", text="A workspace export can be scheduled.")
    [task] = _call(client, agent, "claim_agent_task", kind="ingest")["tasks"]
    payload = {"kind": "capability", "text": "a workspace export can be scheduled"}
    emit = {
        "ops": [
            {
                "op": "upsert_statement",
                "payload_json": json.dumps(payload),
                "rationale": "new",
                "targets_existing": [],
            }
        ],
        "ledger": [_row("a workspace export can be scheduled", "new", ["stm_x"])],
        "flagged": [],
        "skipped_duplicates": [],
    }
    monkeypatch.delitem(server._ORIG_SIGNATURES, "upsert_statement")

    def submit() -> dict:
        return _call(
            client, agent, "submit_agent_task", task_id=task["id"], result=emit
        )

    while (last := submit())["status"] == "refused":
        pass

    followed = _call(client, agent, "get_agent_task", task_id=task["id"])
    assert followed["status"] == "failed"
    assert "registry could not be read" in json.dumps(last)
    assert "registry could not be read" in json.dumps(followed)
    assert "upsert_statement" not in json.dumps(followed)


def test_an_agent_connect_pass_records_what_it_looked_at(client):  # noqa: F811
    from mycelium import runtime

    admin = _bearer("admin")
    _public, hidden, _entity = _corpus(client, admin)
    lone = _call(
        client,
        admin,
        "upsert_statement",
        kind="state",
        text="An invoice lists every workspace seat.",
        links=[],
        allow_phrasing_violations=True,
    )["statement_id"]
    _select_agent(client, admin, "connect")
    writer = _bearer("writer")

    def offered() -> set[str]:
        page = client.get(
            "/api/knowledge-health/statements/isolated?to_connect=true", headers=admin
        ).json()
        return {item["id"] for item in page["items"]}

    assert lone in offered()
    queued = _call(client, writer, "connect_statements", statement_ids=[lone])
    assert queued["outcome"] == "waiting_for_agent"
    assert lone not in offered()
    [task] = _call(client, writer, "claim_agent_task", kind="connect")["tasks"]
    assert lone in task["brief"]["input"]
    _reconcile(client, writer, task["id"])
    done = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result={
            "ops": [],
            "ledger": [_row(lone, "duplicate", [hidden])],
            "flagged": [],
            "skipped_duplicates": [],
        },
    )
    assert done["status"] == "accepted", done
    looked = runtime.db().execute(
        "SELECT neighbours FROM curation_attempts WHERE item_id = ?", (lone,)
    )
    assert [row[0] for row in looked] == [f'["{hidden}"]']


def test_an_agent_alias_scan_keeps_only_evidence_from_the_selection(client):  # noqa: F811
    admin = _bearer("admin")
    public, hidden, entity = _corpus(client, admin)
    _select_agent(client, admin, "alias_discovery")
    writer = _bearer("writer")

    r = client.post(
        "/api/alias-suggestions/scan", headers=writer, json={"statement_ids": [public]}
    )
    assert r.status_code == 200, r.text
    queued = r.json()
    assert queued["suggestions"] == [] and queued["agent_task"]
    [task] = _call(client, writer, "claim_agent_task", kind="alias_discovery")["tasks"]
    assert SECRET not in task["brief"]["input"].split('"concepts"')[0]

    def proposal(statement_id: str) -> dict:
        return {
            "suggestions": [
                {
                    "entity_id": entity,
                    "alias": "CSV file",
                    "quote": "downloads as a CSV file",
                    "reason": "Names the export by its file.",
                    "ambiguity": "",
                    "statement_id": statement_id,
                }
            ]
        }

    outside = _call(
        client,
        writer,
        "submit_agent_task",
        task_id=task["id"],
        result=proposal(hidden),
    )
    assert outside["status"] == "refused"
    assert outside["findings"][0]["check"] == "evidence"
    kept = _call(
        client, writer, "submit_agent_task", task_id=task["id"], result=proposal(public)
    )
    assert kept["status"] == "accepted", kept
    pending = client.get("/api/alias-suggestions", headers=admin).json()
    [entry] = pending["suggestions"]
    assert entry["suggestion"]["model"].startswith("agent:")
    assert entry["suggestion"]["proposal"]["alias"] == "CSV file"


def test_health_links_an_external_ingestion_only_for_its_requester(client):  # noqa: F811
    admin = _bearer("admin")
    writer = _bearer("writer")
    _select_agent(client, admin, "ingest")
    for caller, digit in [(admin, "a"), (writer, "b")]:
        _call(
            client,
            caller,
            "request_ingestion",
            request_id="ing_" + digit * 32,
            text="private notes",
        )
    params = {"job_kind": "ingest", "job_status": "waiting", "job_page": 1}
    jobs = _call(client, admin, "get_knowledge_health", **params)["operations"]
    assert jobs["total"] == jobs["active_count"] == 2
    assert {job["target_id"] for job in jobs["active"]} == {None, "ing_" + "a" * 32}
    assert all(job["agent_id"] for job in jobs["active"])
    assert "private notes" not in str(jobs)
    assert _call(client, writer, "get_knowledge_health", **params)["operations"] is None
