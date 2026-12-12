"""Statement link authoring rejects entity endpoints atomically."""

from __future__ import annotations

from app_helpers import _client, _entity, _stmt
from mycelium import store


def test_add_links_rejects_mixed_batch_before_any_mutation(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        e = _entity(client, "User")
        s1, s2 = _stmt(client, "alpha"), _stmt(client, "beta")
        first = client.post(
            "/add-links",
            json={"links": [{"from_id": s1, "to_id": s2, "link_type": "triggers"}]},
        )
        assert first.json() == {"inserted": 1}
        r = client.post(
            "/add-links",
            json={
                "links": [
                    {"from_id": s1, "to_id": s2, "link_type": "triggers"},
                    {"from_id": e, "to_id": s1, "link_type": "performs"},
                ]
            },
        )
        assert r.status_code == 400
        assert "statement-to-statement" in r.json()["detail"]
        assert (
            store.substrate_connection()
            .execute("SELECT COUNT(*) AS n FROM statement_links")
            .fetchone()["n"]
            == 1
        )


def test_every_entity_endpoint_via_add_links_is_rejected(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        e1, e2 = _entity(client, "User"), _entity(client, "Session")
        for edge in (
            {"from_id": e1, "to_id": e2, "link_type": "contains"},
            {"from_id": e1, "to_id": "stm_missing", "link_type": "performs"},
            {"from_id": "stm_missing", "to_id": e2, "link_type": "produces"},
        ):
            r = client.post("/add-links", json={"links": [edge]})
            assert r.status_code == 400
            assert "add_entity_links" in r.json()["detail"]
