"""Test alias persistence and curator-facing tool validation."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from mycelium import (
    auth_store,
    drafts_store,
    embed,
    migrations,
    server,
    store,
)
from mycelium.server import runtime


@pytest.fixture
def fresh_conn():
    conn = store.connect(":memory:")
    store.migrate(conn)
    return conn


def _app(tmp_path, monkeypatch):
    """Build an isolated server with a fake embedding client."""
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", "off")
    store.reset_substrate()
    auth_store.reset()
    drafts_store.reset()
    runtime._ctx = None
    monkeypatch.setattr(embed, "embed", lambda text: [0.0] * 768)
    from mycelium.http import create_app  # local import: avoid the server/http cycle

    return TestClient(create_app())


def test_migrate_seeds_once_without_resurrecting_deleted_alias(fresh_conn):
    before = [dict(row) for row in store.list_link_type_aliases(fresh_conn)]
    assert before
    assert store.seed_link_type_aliases(fresh_conn) == 0
    assert [dict(row) for row in store.list_link_type_aliases(fresh_conn)] == before

    assert store.delete_link_type_alias(fresh_conn, "contains", "includes") is True
    assert store.seed_link_type_aliases(fresh_conn) == 0
    aliases_for_contains = store.list_link_type_aliases(fresh_conn, "contains")
    assert "includes" not in {row["alias"] for row in aliases_for_contains}


def test_upsert_normalizes_and_updates_provenance(fresh_conn):
    created = store.upsert_link_type_alias(
        fresh_conn, "custom-fallback", "  Falls  Back TO "
    )
    assert created is True

    created = store.upsert_link_type_alias(
        fresh_conn,
        "custom-fallback",
        "falls back to",
        provenance="absorbed",
        score=0.75,
    )
    assert created is False
    row = store.list_link_type_aliases(fresh_conn, "custom-fallback")[0]
    assert row["alias"] == "falls back to"
    assert row["provenance"] == "absorbed"
    assert row["score"] == 0.75


def test_delete_alias_is_idempotent(fresh_conn):
    store.upsert_link_type_alias(fresh_conn, "custom", "discard me")

    assert store.delete_link_type_alias(fresh_conn, "custom", " DISCARD  ME ") is True
    assert store.delete_link_type_alias(fresh_conn, "custom", "discard me") is False


def test_list_aliases_filters_by_link_type(fresh_conn):
    rows = store.list_link_type_aliases(fresh_conn, "proceeds")
    assert rows
    assert {row["link_type"] for row in rows} == {"proceeds"}


def test_migrate_sets_alias_schema_version(fresh_conn):
    assert (
        fresh_conn.execute("PRAGMA user_version").fetchone()[0]
        == migrations.CURRENT_VERSION
    )


def test_tool_stores_automatic_provenance_and_score(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch):
        result = server.upsert_link_type_alias(
            "proceeds",
            "then after",
            provenance="auto",
            score=0.83,
        )

        assert result == {
            "link_type": "proceeds",
            "alias": "then after",
            "provenance": "auto",
            "score": 0.83,
            "direction": "forward",
            "created": True,
        }
        row = next(
            row
            for row in store.list_link_type_aliases(server._db(), "proceeds")
            if row["alias"] == "then after"
        )
        assert row["provenance"] == "auto"
        assert row["score"] == 0.83


@pytest.mark.parametrize("provenance", ["seed", "whatever"])
def test_tool_rejects_unassertable_provenance(tmp_path, monkeypatch, provenance):
    with _app(tmp_path, monkeypatch):
        with pytest.raises(ValueError):
            server.upsert_link_type_alias(
                "proceeds",
                "then after",
                provenance=provenance,
            )


@pytest.mark.parametrize("score", [1.5, -2.0])
def test_tool_rejects_score_outside_cosine_range(tmp_path, monkeypatch, score):
    with _app(tmp_path, monkeypatch):
        with pytest.raises(ValueError):
            server.upsert_link_type_alias(
                "proceeds",
                "then after",
                provenance="auto",
                score=score,
            )


def test_tool_accepts_none_score(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch):
        result = server.upsert_link_type_alias(
            "proceeds",
            "then after",
            score=None,
        )

        assert result["score"] is None


def test_curator_reassertion_retags_automatic_alias(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch):
        server.upsert_link_type_alias(
            "proceeds",
            "then after",
            provenance="auto",
            score=0.83,
        )

        result = server.upsert_link_type_alias("proceeds", "then after")

        assert result["created"] is False
        assert result["provenance"] == "curator"
        assert result["score"] is None
        row = next(
            row
            for row in store.list_link_type_aliases(server._db(), "proceeds")
            if row["alias"] == "then after"
        )
        assert row["provenance"] == "curator"
        assert row["score"] is None


@pytest.mark.parametrize("provenance", ["auto", "auto:low-confidence"])
def test_tool_requires_a_score_for_automatic_provenance(
    tmp_path, monkeypatch, provenance
):
    with _app(tmp_path, monkeypatch):
        with pytest.raises(ValueError):
            server.upsert_link_type_alias(
                "proceeds",
                "then after",
                provenance=provenance,
            )
