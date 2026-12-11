"""Integration tests for derived mentions: the sync statement-upsert path,
auto-plural generation, historical approvals, and the async recompute
worker. Exercises the real server functions with a stubbed embedder.
"""

from __future__ import annotations

import zlib

import numpy as np
import pytest

from mycelium import embed, mention_worker, server, store
from mycelium.server import runtime


def _embed(text: str) -> list[float]:
    seed = zlib.crc32(text.encode()) & 0xFFFFFFFF
    return np.random.default_rng(seed).standard_normal(768).astype(np.float32).tolist()


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "embed", _embed)
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    runtime._ctx = None
    server.init(tmp_path)  # worker disabled in tests (conftest); we drain by hand
    return server


def _mentions(sid: str) -> list[str]:
    return sorted(
        r["name"] for r in store.get_mentions(store.substrate_connection(), sid)
    )


def _pending(status: str = "open") -> list[str]:
    return sorted(
        p["name"]
        for p in store.substrate_connection().execute(
            "SELECT n.text AS name FROM pending_mentions p JOIN names n ON n.id = p.name_id "
            + {
                "open": "WHERE p.approved_at IS NULL AND p.rejected_at IS NULL",
                "approved": "WHERE p.approved_at IS NOT NULL",
                "all": "",
            }[status]
        )
    )


# ─── sync derivation ──────────────────────────────────────────────────────


def test_mentions_derived_from_text(srv):
    srv.upsert_entity(name="reviewer", description="a reviewer")
    sid = srv.upsert_statement(kind="state", text="the reviewer is screened", links=[])[
        "statement_id"
    ]
    assert _mentions(sid) == ["reviewer"]


def test_explicit_mention_tools_are_gone(srv):
    names = {t.__name__ for t in server.TOOLS}
    assert "add_mentions" not in names
    assert "remove_mentions" not in names
    import inspect

    params = set(inspect.signature(srv.upsert_statement).parameters)
    assert "mentions" not in params and "strict_mentions" not in params


def test_unknown_words_create_nothing(srv):
    # Statements no longer auto-create entities; an unmentioned word links nothing.
    sid = srv.upsert_statement(
        kind="state", text="something undefined happens", links=[]
    )["statement_id"]
    assert _mentions(sid) == []
    assert store.list_entities(store.substrate_connection()) == []


def test_editing_text_rederives(srv):
    srv.upsert_entity(name="dashboard", description="x")
    srv.upsert_entity(name="invoice", description="y")
    sid = srv.upsert_statement(kind="state", text="the dashboard loads", links=[])[
        "statement_id"
    ]
    assert _mentions(sid) == ["dashboard"]
    srv.replace_text(id=sid, text="the invoice loads")
    assert _mentions(sid) == ["invoice"]


# ─── suspect review queue ──────────────────────────────────────────────────


def _short_alias(srv, alias: str = "flow", name: str = "workflow") -> str:
    entity = srv.upsert_entity(name=name, description="a flow")["entity_id"]
    srv.upsert_name(alias, entity)
    return entity


def test_short_preferred_name_is_a_mention(srv):
    srv.upsert_entity(name="flow", description="a flow")
    sid = srv.upsert_statement(kind="state", text="the flows halt", links=[])[
        "statement_id"
    ]
    assert [
        r["entity_id"] for r in store.get_mentions(store.substrate_connection(), sid)
    ] == [store.get_name_by_text(store.substrate_connection(), "flow")["entity_id"]]


def test_preferring_a_short_alias_makes_it_a_mention(srv):
    entity = _short_alias(srv)
    sid = srv.upsert_statement(kind="state", text="the flow halts", links=[])[
        "statement_id"
    ]
    plural = srv.upsert_statement(kind="state", text="two flows halt", links=[])[
        "statement_id"
    ]
    assert _mentions(sid) == _mentions(plural) == []
    conn = store.substrate_connection()
    with store.transaction(conn):
        store.set_preferred_name(
            conn, entity, store.get_name_by_text(conn, "flow")["id"]
        )
    mention_worker.drain(conn)
    assert _mentions(sid) == ["flow"]
    assert _mentions(plural) == ["flows"]
    with store.transaction(conn):
        store.set_preferred_name(
            conn, entity, store.get_name_by_text(conn, "workflow")["id"]
        )
    mention_worker.drain(conn)
    assert _mentions(sid) == _mentions(plural) == []


def test_approval_survives_its_name_being_preferred_for_a_while(srv):
    entity = _short_alias(srv)
    sid = srv.upsert_statement(kind="state", text="the flow halts", links=[])[
        "statement_id"
    ]
    _legacy_approve(sid, "flow")
    conn = store.substrate_connection()
    for name in ("flow", "workflow"):
        with store.transaction(conn):
            store.set_preferred_name(
                conn, entity, store.get_name_by_text(conn, name)["id"]
            )
        mention_worker.drain(conn)
        assert _mentions(sid) == ["flow"]
    assert _pending("approved") == ["flow"]


def test_suspect_name_is_a_candidate_without_a_review_task(srv):
    entity = _short_alias(srv)
    sid = srv.upsert_statement(kind="state", text="the flow halts", links=[])[
        "statement_id"
    ]
    assert _mentions(sid) == []
    assert _pending() == []
    page = srv.get_mention_candidates(entity)
    assert [(m["statement_id"], m["match"]) for m in page["matches"]] == [
        (sid, "possible")
    ]


def _legacy_approve(sid: str, name: str) -> None:
    conn = store.substrate_connection()
    nid = store.get_name_by_text(conn, name)["id"]
    conn.execute(
        "INSERT INTO pending_mentions (statement_id, name_id, created_at, approved_at) "
        "VALUES (?, ?, '2026-08-01', '2026-08-01')",
        (sid, nid),
    )
    conn.execute(
        "INSERT INTO statement_mentions (statement_id, name_id) VALUES (?, ?)",
        (sid, nid),
    )


def test_approved_mention_survives_unrelated_recompute(srv):
    # An approval is asserted truth: a recompute triggered by an UNRELATED
    # name change must not silently destroy it.
    _short_alias(srv)  # suspect
    srv.upsert_entity(name="dashboard", description="distinct")  # distinctive
    sid = srv.upsert_statement(
        kind="state", text="the flow drives the dashboard", links=[]
    )["statement_id"]
    assert _mentions(sid) == ["dashboard"]
    _legacy_approve(sid, "flow")
    assert _mentions(sid) == ["dashboard", "flow"]
    # Unrelated name change anywhere → this statement gets recomputed.
    srv.upsert_entity(name="invoice", description="elsewhere")
    mention_worker.drain(store.substrate_connection())
    # The human-approved "flow" mention persists; nothing silently dropped.
    assert _mentions(sid) == ["dashboard", "flow"]
    assert _pending("approved") == ["flow"]
    assert _pending("open") == []


def test_approved_mention_dropped_when_text_no_longer_matches(srv):
    # If the statement is edited so the approved name no longer appears, the
    # mention correctly goes away (it reflects the text, not a frozen vote).
    _short_alias(srv)
    sid = srv.upsert_statement(kind="state", text="the flow halts", links=[])[
        "statement_id"
    ]
    _legacy_approve(sid, "flow")
    assert _mentions(sid) == ["flow"]
    srv.replace_text(id=sid, text="the system halts")  # "flow" gone from text
    assert _mentions(sid) == []
    assert _pending("all") == []


# ─── auto-plurals ──────────────────────────────────────────────────────────


def test_plural_auto_generated_and_matches(srv):
    srv.upsert_entity(name="reviewer", description="x")
    plural = store.get_name_by_text(store.substrate_connection(), "reviewers")
    assert plural is not None and plural["generated_from_name_id"] is not None
    sid = srv.upsert_statement(kind="event", text="five reviewers arrived", links=[])[
        "statement_id"
    ]
    # Matched via the generated plural; deduped to one mention for the entity.
    rows = store.get_mentions(store.substrate_connection(), sid)
    assert [r["name"] for r in rows] == ["reviewers"]


def test_plural_collision_is_skipped(srv):
    # "status" has no confident plural → no generated child, no crash.
    srv.upsert_entity(name="status", description="x")
    assert (
        store.get_generated_children(
            store.substrate_connection(),
            store.get_name_by_text(store.substrate_connection(), "status")["id"],
        )
        == []
    )


# ─── async recompute worker ────────────────────────────────────────────────


def test_new_name_recomputes_existing_statement(srv):
    sid = srv.upsert_statement(kind="state", text="the dashboard is ready", links=[])[
        "statement_id"
    ]
    assert _mentions(sid) == []  # no such entity yet
    srv.upsert_entity(name="dashboard", description="x")  # enqueues a scan
    assert store.count_open_recompute(store.substrate_connection()) > 0
    mention_worker.drain(store.substrate_connection())
    assert _mentions(sid) == ["dashboard"]
    assert store.count_open_recompute(store.substrate_connection()) == 0


def test_delete_name_recomputes_shadowed_entity(srv):
    # "machine learning" (distinctive) shadows "learning" by maximal munch;
    # deleting it should let "learning" surface on recompute. (Both names are
    # long enough to be distinctive, not suspect.)
    srv.upsert_entity(name="machine learning", description="x")
    srv.upsert_entity(name="learning", description="y")
    sid = srv.upsert_statement(
        kind="state", text="the machine learning pipeline ships", links=[]
    )["statement_id"]
    assert _mentions(sid) == ["machine learning"]
    ml = store.get_name_by_text(store.substrate_connection(), "machine learning")["id"]
    srv.delete_name(name_id=ml)
    mention_worker.drain(store.substrate_connection())
    assert _mentions(sid) == ["learning"]


def test_merge_entities_recomputes(srv):
    srv.upsert_entity(name="embedder", description="x")
    srv.upsert_entity(name="vectorizer", description="y")
    s_r = srv.upsert_statement(kind="state", text="the embedder runs", links=[])[
        "statement_id"
    ]
    s_h = srv.upsert_statement(kind="state", text="the vectorizer runs", links=[])[
        "statement_id"
    ]
    r_eid = store.get_name_by_text(store.substrate_connection(), "embedder")[
        "entity_id"
    ]
    h_eid = store.get_name_by_text(store.substrate_connection(), "vectorizer")[
        "entity_id"
    ]
    srv.merge_entities(from_entity_id=r_eid, into_entity_id=h_eid)
    mention_worker.drain(store.substrate_connection())
    # Both statements now resolve their mention to the surviving entity.
    assert (
        store.get_mentions(store.substrate_connection(), s_r)[0]["entity_id"] == h_eid
    )
    assert (
        store.get_mentions(store.substrate_connection(), s_h)[0]["entity_id"] == h_eid
    )


def test_delete_statement_clears_derived_rows(srv):
    _short_alias(srv)  # historical approval fixture
    srv.upsert_entity(name="dashboard", description="y")  # distinctive → mention
    sid = srv.upsert_statement(
        kind="state", text="the dashboard and the flow", links=[]
    )["statement_id"]
    assert _mentions(sid) == ["dashboard"]
    _legacy_approve(sid, "flow")
    assert _pending("approved") == ["flow"]
    srv.delete_statement(id=sid)
    assert store.get_mentions(store.substrate_connection(), sid) == []
    assert _pending() == []
