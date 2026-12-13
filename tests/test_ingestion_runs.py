"""Restart and retry through the same HTTP surface used by Ingest."""

from audience_corpus import _bearer, client  # noqa: F401
from mycelium import ingest, model_settings, operations, runtime
from mycelium.ingest.draft import InProcessDraftEmitter
from mycelium.server import ingestions
from settings_helpers import save_model


def test_recovery_reuses_text_or_links_to_the_existing_draft(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(model_settings, "claude_configuration_error", lambda: None)
    save_model("ingest", provider="claude", claude_model="claude-sonnet-5-5")
    scheduled = []
    monkeypatch.setattr(
        ingestions._runs, "spawn", lambda key, work: scheduled.append(work)
    )
    owner = _bearer("drafter")
    before, after = ("ing_" + digit * 32 for digit in "ab")
    for run_id in (before, after):
        response = client.post(
            "/request-ingestion",
            headers=owner,
            json={"request_id": run_id, "text": "source notes"},
        )
        assert response.status_code == 200, response.text
    db = runtime.drafts_db()
    jobs = operations.snapshot(db, runtime.prompts_db()).active
    assert {job.id for job in jobs if job.kind == "ingest"} == {before, after}
    draft, _ = InProcessDraftEmitter(after).create(
        title="Partial",
        kind="upsert_entity",
        payload={"name": "Export", "description": "Notes"},
    )
    ingestions.mark_interrupted()
    runs = {
        run["id"]: run
        for run in client.post("/list-ingestions", headers=owner, json={}).json()[
            "runs"
        ]
    }
    assert runs[after]["draft_id"] == draft
    assert "missing changes" in runs[after]["reason"]
    assert runs[before]["status"] == "failed"
    assert (
        client.post(
            "/retry-ingestion", headers=owner, json={"run_id": after, "attempt": 1}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/retry-ingestion",
            headers=_bearer("writer"),
            json={"run_id": before, "attempt": 1},
        ).status_code
        == 400
    )
    scheduled.clear()
    for _ in range(2):
        retried = client.post(
            "/retry-ingestion", headers=owner, json={"run_id": before, "attempt": 1}
        )
        assert retried.json()["attempt"] == 2
    [work] = scheduled

    def extract(text: str, **_kwargs: object) -> ingest.NothingToIngest:
        assert text == "source notes"
        return ingest.NothingToIngest(reason="all duplicates")

    monkeypatch.setattr(ingest, "run_ingest", extract)
    work()
    assert [
        tuple(row) for row in db.execute("SELECT status,source FROM ingest_runs")
    ] == [("done", None)] * 2


def test_ingestion_history_pages_and_direct_links_are_owner_scoped(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(model_settings, "claude_configuration_error", lambda: None)
    save_model("ingest", provider="claude", claude_model="claude-sonnet-5-5")
    monkeypatch.setattr(ingestions._runs, "spawn", lambda key, work: None)
    owner = _bearer("writer")
    for n in range(21):
        response = client.post(
            "/request-ingestion",
            headers=owner,
            json={
                "request_id": f"ing_{n:032x}",
                "title": f"Notes {n}",
                "text": "private",
            },
        )
        assert response.status_code == 200
    recent = client.post("/list-ingestions", headers=owner, json={}).json()
    assert len(recent["runs"]) == 20 and recent["has_more"]
    older = client.post("/list-ingestions", headers=owner, json={"offset": 20}).json()
    [run] = older["runs"]
    assert run["title"] == "Notes 0" and not older["has_more"]
    body = {"run_id": run["id"]}
    assert client.post("/list-ingestions", headers=owner, json=body).json() == older
    assert (
        client.post("/list-ingestions", headers=_bearer("admin"), json=body).json()[
            "runs"
        ]
        == []
    )
