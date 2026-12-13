"""The admin's setup checklist and the warning for blocked background work."""

from __future__ import annotations

import pytest

from docgen_helpers import _profile
from mycelium import (
    agent_tasks,
    audiences,
    auth,
    docs_store,
    model_settings,
    product_settings,
    quarantine,
    runtime,
    setup_checklist,
    store,
)
from product_settings_helpers import set_product
from review_helpers import _app
from settings_helpers import save_model, set_review_controls


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(
        "mycelium.model_settings.claude_configuration_error",
        lambda: "Configure Anthropic credentials on the server.",
    )
    with _app(tmp_path, monkeypatch) as client:
        yield client


def _steps(client) -> dict[str, dict]:
    return {step["id"]: step for step in client.get("/api/setup").json()["steps"]}


def test_a_fresh_instance_lists_what_is_left(client):
    steps = _steps(client)
    assert {key: step["status"] for key, step in steps.items()} == {
        "credentials": "todo",
        "models": "todo",
        "audiences": "todo",
        "profile": "todo",
        "github": "todo",
        "review": "todo",
    }
    assert "used by Ask" in steps["credentials"]["detail"]
    assert steps["models"]["detail"].startswith("Choose a model for Ask, Ingestion")
    assert (steps["github"]["optional"], steps["github"]["section"]) == (
        True,
        "documentation",
    )


def test_steps_complete_from_saved_settings(client, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    monkeypatch.setattr(
        "mycelium.model_settings.claude_configuration_error", lambda: None
    )
    with store.transaction(runtime.db()):
        statement = store.create_statement(runtime.db(), "state", "exports are csv")
        store.audience_labels.set_label(
            runtime.db(),
            statement,
            ["internal-technical"],
            source="curator",
            reason="r",
        )
    audiences.save(
        "external-technical",
        audiences.SaveAudience(
            name="Integrators", scope="external", description="API users.", revision=1
        ),
        auth.LOCAL_ADMIN,
    )

    _profile(None, "external-technical")
    set_review_controls(mode="off")
    for action in model_settings.ACTIONS:
        if action != "draft_review":
            save_model(action, claude_model="claude-sonnet-5-5")

    steps = _steps(client)
    assert {key for key, step in steps.items() if step["status"] == "todo"} == {
        "github"
    }
    assert steps["review"]["detail"] == "Draft review: Off."


def test_dismissed_steps_count_as_settled(client):
    for step in ("credentials", "models", "audiences", "profile", "github"):
        assert (
            client.put(f"/api/setup/steps/{step}", json={"dismissed": True}).status_code
            == 200
        )
    view = client.put("/api/setup/steps/review", json={"dismissed": True}).json()
    assert view["complete"] is True
    assert {step["status"] for step in view["steps"]} == {"dismissed"}

    view = client.put("/api/setup/steps/review", json={"dismissed": False}).json()
    assert view["complete"] is False


def test_background_work_without_credentials_is_reported_once_per_worker(client):
    save_model("draft_review", provider="openai", openai_model="gpt-5.4")
    set_review_controls(mode="review-only")
    set_product(product_settings.ConnectSettings(describe_concepts=True))

    blocked = client.get("/api/setup").json()["blocked"]
    assert [item["worker"] for item in blocked] == [
        "Draft review",
        "Audience labelling",
        "Automatic curation",
    ]
    assert (
        client.get("/api/knowledge-health").json()["operations"]["blocked"] == blocked
    )
    assert "OPENAI_API_KEY" in blocked[0]["reason"]


def test_health_shows_delegated_work_once_and_failed_runs_without_inputs(client):
    conn = runtime.drafts_db()
    run = docs_store.create_run(conn, prompt="private prompt", created_by=None)
    failed = docs_store.create_run(conn, prompt="private prompt", created_by=None)
    docs_store.finish_run(conn, failed, outcome="failed", error="Review unavailable")
    with store.transaction(conn):
        writer = agent_tasks.create(
            conn, "documentation", subject_id=run, state={"private": "brief"}
        )
        conn.execute(
            "UPDATE agent_tasks SET status = 'in_review' WHERE id = ?", (writer,)
        )
        task = agent_tasks.create(conn, "document_review", subject_id=run, state={})
        conn.execute(
            "UPDATE agent_tasks SET status = 'claimed', expires_at = '2000-01-01' WHERE id = ?",
            (task,),
        )
    response = client.get("/api/knowledge-health")
    jobs = response.json()["operations"]
    assert jobs["active_count"] == 1
    [active] = jobs["active"]
    assert (active["id"], active["agent_id"], active["status"]) == (
        run,
        task,
        "waiting",
    )
    [failure] = jobs["recent"]
    assert (failure["target"], failure["target_id"], failure["reason"]) == (
        "run",
        failed,
        "Review unavailable",
    )
    assert "private" not in response.text


def test_only_admins_see_the_checklist(client):
    conn = runtime.auth_db()
    with store.transaction(conn):
        user = auth.create_user(conn, name="w", role="writer", type="service")
        raw, _ = auth.issue_token(conn, user_id=user, name="t", scope="writer")
    response = client.get("/api/setup", headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 403


def test_quarantine_does_not_count_a_destination_as_publishing(monkeypatch):
    destination = product_settings.DestinationSettings(
        name="docs",
        path_template="docs/{slug}.md",
        owner="example",
        repo="handbook",
        base_branch="main",
        binding="github",
    )
    monkeypatch.setattr(
        product_settings,
        "get",
        lambda model, conn=None: product_settings.DocumentationSettings(
            destinations=(destination,)
        ),
    )
    assert setup_checklist._github(None)[0] == "done"

    monkeypatch.setenv(quarantine.ENV, "1")
    assert setup_checklist._github(None) == (
        "todo",
        "Quarantine refuses GitHub delivery, so docs gets nothing.",
    )


def test_background_pages_follow_the_replacement_and_record_progress(client):
    conn = runtime.drafts_db()
    for _ in range(31):
        run = docs_store.create_run(conn, prompt="private", created_by=None)
        docs_store.finish_run(conn, run, outcome="failed")
    task = agent_tasks.create(conn, "documentation", subject_id=run, state={})
    agent_tasks.finish(conn, task, "failed", error="expired")
    path = (
        "/api/knowledge-health?job_kind=documentation&job_status=attention&job_page=2"
    )
    jobs = client.get(path).json()["operations"]
    assert jobs["total"] == 31 and len(jobs["recent"]) == 1
    retry = docs_store.create_run(conn, prompt="private", created_by=None, retry_of=run)
    docs_store.record_progress(conn, retry, {"activity": "reading"})
    assert client.get(path).json()["operations"]["total"] == 30
    jobs = client.get("/api/knowledge-health?job_status=active").json()["operations"]
    [active] = jobs["active"]
    assert (
        active["id"] == retry
        and active["updated_at"]
        == conn.execute(
            "SELECT progress_at FROM documentation_runs WHERE id=?", (retry,)
        ).fetchone()[0]
    )
    assert (
        client.get("/api/knowledge-health?job_status=recovered").json()["operations"][
            "total"
        ]
        == 0
    )
    docs_store.finish_run(conn, retry, outcome="document_written", document_id="doc_1")
    [job] = client.get("/api/knowledge-health?job_status=recovered").json()[
        "operations"
    ]["recent"]
    assert job["id"] == retry and job["target_id"] == retry
