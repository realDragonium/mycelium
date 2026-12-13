"""Knowledge-gap reporting + management tests.

Covers the round-trip: agent files via report_knowledge_gap → row
exists → HTTP list returns it → PATCH resolves it → row reflects
the terminal state. Also confirms a reader can call the report tool
(per the role= override on @tool).
"""

import pytest
from fastapi.testclient import TestClient

from mycelium import auth, auth_store, runtime, server, store


def _reset_server() -> None:
    store.reset_substrate()
    auth_store.reset()
    runtime.ctx = None


def _app(tmp_path, monkeypatch, *, auth_mode: str = "off"):
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", auth_mode)
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "test-session-secret")
    _reset_server()
    from mycelium import embed

    monkeypatch.setattr(embed, "embed", lambda t: [0.0] * 768)
    from mycelium.http import create_app

    return TestClient(create_app())


def test_report_knowledge_gap_creates_open_row(tmp_path, monkeypatch):
    """The tool inserts a row that's neither resolved nor dismissed,
    so it shows up as 'open' in the HTTP list."""
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        result = server.report_knowledge_gap("Missing coverage for invoicing flow.")
        assert "gap_id" in result

        r = client.get("/api/knowledge-gaps?status=open")
        gaps = r.json()["gaps"]
        assert len(gaps) == 1
        assert gaps[0]["status"] == "open"
        assert gaps[0]["text"] == "Missing coverage for invoicing flow."


def test_report_names_what_it_is_about(tmp_path, monkeypatch):
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        statement_id = server.upsert_statement(
            kind="state", text="The invoice is paid.", links=[]
        )["statement_id"]

        server.report_knowledge_gap("Who pays it?", statement_id=statement_id)
        with pytest.raises(ValueError, match="statement 'stm_missing' not found"):
            server.report_knowledge_gap("Lost.", statement_id="stm_missing")
        with pytest.raises(ValueError, match="draft 'drf_missing' not found"):
            server.report_knowledge_gap("Lost.", draft_id="drf_missing")

        [gap] = client.get("/api/knowledge-gaps").json()["gaps"]
        assert gap["statement_id"] == statement_id
        assert gap["draft_id"] is None
        assert gap["document_id"] is None


def test_reader_can_report_gap_over_mcp(tmp_path, monkeypatch):
    """Per the role= override on @tool, a reader's principal still
    passes the call-time gate for report_knowledge_gap. Test by
    setting the contextvar directly — same path the streamable-HTTP
    transport uses."""
    client = _app(tmp_path, monkeypatch, auth_mode="on")
    with client:
        token = auth.current_principal.set(
            auth.Principal(id="r", name="Reader", role="reader", type="human"),
        )
        try:
            result = server.report_knowledge_gap("Reader-filed gap.")
            assert "gap_id" in result
        finally:
            auth.current_principal.reset(token)


def test_resolve_and_dismiss(tmp_path, monkeypatch):
    """PATCH transitions update the right terminal column, and the
    derived `status` flips accordingly."""
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        a = server.report_knowledge_gap("To resolve")
        b = server.report_knowledge_gap("To dismiss")

        r = client.patch(
            f"/api/knowledge-gaps/{a['gap_id']}", json={"action": "resolve"}
        )
        assert r.status_code == 200
        assert r.json()["gap"]["status"] == "resolved"
        assert r.json()["gap"]["resolved_at"]

        r = client.patch(
            f"/api/knowledge-gaps/{b['gap_id']}", json={"action": "dismiss"}
        )
        assert r.status_code == 200
        assert r.json()["gap"]["status"] == "dismissed"
        assert r.json()["gap"]["dismissed_at"]

        # Open filter drops both.
        open_gaps = client.get("/api/knowledge-gaps?status=open").json()["gaps"]
        assert open_gaps == []

        # Specific filters return only the matching row.
        resolved = client.get("/api/knowledge-gaps?status=resolved").json()["gaps"]
        assert len(resolved) == 1 and resolved[0]["text"] == "To resolve"


def test_reopen_clears_terminal_timestamps(tmp_path, monkeypatch):
    """Reopen is the round-trip path — moves a row back to 'open' and
    clears whichever terminal columns were set."""
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        a = server.report_knowledge_gap("To bounce")
        client.patch(f"/api/knowledge-gaps/{a['gap_id']}", json={"action": "resolve"})
        r = client.patch(
            f"/api/knowledge-gaps/{a['gap_id']}", json={"action": "reopen"}
        )
        body = r.json()["gap"]
        assert body["status"] == "open"
        assert body["resolved_at"] is None
        assert body["dismissed_at"] is None


def test_invalid_action_rejected(tmp_path, monkeypatch):
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        a = server.report_knowledge_gap("X")
        r = client.patch(
            f"/api/knowledge-gaps/{a['gap_id']}", json={"action": "destroy"}
        )
        assert r.status_code == 400


def test_unknown_gap_returns_404(tmp_path, monkeypatch):
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        r = client.patch(
            "/api/knowledge-gaps/does-not-exist", json={"action": "resolve"}
        )
        assert r.status_code == 404


def test_empty_text_rejected(tmp_path, monkeypatch):
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        import pytest

        with pytest.raises(ValueError):
            server.report_knowledge_gap("   ")


def test_only_a_real_writer_changes_a_gaps_status(tmp_path, monkeypatch):
    """Reporting stays open to readers; deciding a report is addressed is
    curation. A drafter passes the writer gate for tools, so it must be
    excluded explicitly."""
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "gap-test-secret")
    client = _app(tmp_path, monkeypatch, auth_mode="on")
    with client:
        conn = runtime.auth_db()
        bearers = {}
        with store.transaction(conn):
            for role in ("reader", "drafter", "writer"):
                uid = auth.create_user(
                    conn,
                    name=role,
                    role=role,
                    type="human",
                    email=f"{role}@example.com",
                )
                raw, _ = auth.issue_token(conn, user_id=uid, name="t", scope=role)
                bearers[role] = {"Authorization": f"Bearer {raw}"}

        r = client.post(
            "/report-knowledge-gap",
            json={"text": "Exports?"},
            headers=bearers["reader"],
        )
        assert r.status_code == 200
        gap_id = r.json()["gap_id"]

        for role in ("reader", "drafter"):
            listed = client.get("/api/knowledge-gaps", headers=bearers[role]).json()
            assert listed["can_write"] is False
            r = client.patch(
                f"/api/knowledge-gaps/{gap_id}",
                json={"action": "resolve"},
                headers=bearers[role],
            )
            assert r.status_code == 403, role

        listed = client.get("/api/knowledge-gaps", headers=bearers["writer"]).json()
        assert listed["can_write"] is True
        r = client.patch(
            f"/api/knowledge-gaps/{gap_id}",
            json={"action": "resolve"},
            headers=bearers["writer"],
        )
        assert r.status_code == 200


def test_search_page_and_competing_decisions(tmp_path, monkeypatch):
    client = _app(tmp_path, monkeypatch, auth_mode="off")
    with client:
        for i in range(31):
            server.report_knowledge_gap(f"Invoice {i}")
        server.report_knowledge_gap("Unrelated")
        data = client.get("/api/knowledge-gaps?query=invoice&page=2").json()
        assert data["counts"] == {"open": 31, "all": 31}
        [gap] = data["gaps"]
        url = "/api/knowledge-gaps/" + gap["id"]
        decision = {
            "action": "dismiss",
            "reason": "  Duplicate  ",
            "expected_status": "open",
        }
        assert (
            client.patch(url, json=decision).json()["gap"]["closing_reason"]
            == "Duplicate"
        )
        assert (
            client.patch(url, json={**decision, "action": "resolve"}).status_code == 409
        )
        [saved] = client.get(
            "/api/knowledge-gaps", params={"gap_id": gap["id"]}
        ).json()["gaps"]
        assert saved["status"] == "dismissed"
        assert (
            client.patch(url, json={"action": "reopen"}).json()["gap"]["closing_reason"]
            is None
        )
