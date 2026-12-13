import sqlite3
from collections.abc import Iterator
from contextlib import closing
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mycelium import runtime, store
from mycelium.store import read_models


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    with closing(store.connect(":memory:")) as database:
        store.migrate(database)
        yield database


def _ids(records: list[dict[str, object]]) -> set[str]:
    return {str(r["id"]) for r in records}


def test_an_entity_brings_its_statements_their_entities_and_its_links(conn):
    workspace, invoice, sso, export, other = [
        store.create_entity(conn, "") for _ in range(5)
    ]
    primary = store.create_name(conn, "Workspace", workspace)
    alias = store.create_name(conn, "Account", workspace)
    store.set_preferred_name(conn, workspace, primary)
    login = store.create_name(conn, "SSO", sso)
    store.create_name(conn, "Export", export)
    store.create_name(conn, "Unrelated", other)
    bill = store.create_statement(conn, "state", "Billing for the account")
    access = store.create_statement(conn, "state", "Workspace account SSO")
    csv = store.create_statement(conn, "state", "Download CSV")
    store.replace_mentions(conn, bill, [alias])
    store.replace_mentions(conn, access, [primary, alias, login])
    store.insert_links(
        conn, [(access, bill, "enables", None), (bill, csv, "triggers", None)]
    )
    store.insert_entity_links(
        conn,
        [
            (invoice, workspace, "has"),
            (workspace, export, "uses"),
            (export, other, "requires"),
        ],
    )

    part = store.dump_neighbourhood(conn, workspace)

    assert part is not None
    assert _ids(part["statements"]) == {bill, access}
    assert _ids(part["entities"]) == {workspace, invoice, sso, export}
    assert [r["name"] for r in part["entities"]] == [
        "Workspace",
        invoice,
        "SSO",
        "Export",
    ]
    assert {n["text"] for n in part["names"]} == {
        "Workspace",
        "Account",
        "SSO",
        "Export",
    }
    assert [s["mentions"] for s in part["statements"]] == [
        [workspace],
        [workspace, sso],
    ]
    assert part["links"] == [{"from": access, "to": bill, "link_type": "enables"}]
    assert {(link["from"], link["to"]) for link in part["entity_links"]} == {
        (invoice, workspace),
        (workspace, export),
    }


def test_detail_includes_system_lineage_and_conditions_without_unrelated_records(conn):
    system = store.create_entity(conn, "")
    root, parent, child, target, gate, _other = [
        store.create_statement(conn, "state", text)
        for text in ("Root", "Section", "Item", "Export", "Condition", "Other")
    ]
    conn.execute(
        "UPDATE statements SET system_entity_id = ? WHERE id = ?", (system, child)
    )
    store.insert_links(
        conn,
        [
            (root, parent, "contains", None),
            (parent, child, "contains", None),
            (child, target, "requires", {"statement_id": gate}),
        ],
    )
    record = store.dump_neighbourhood(conn, child, detail=True)
    assert record is not None
    assert _ids(record["statements"]) == {root, parent, child, target, gate}
    assert _ids(record["entities"]) == {system}
    condition = store.dump_neighbourhood(conn, gate, detail=True)
    assert condition is not None
    assert _ids(condition["statements"]) == {child, target, gate}
    platform = store.dump_neighbourhood(conn, system, detail=True)
    assert platform is not None
    assert _ids(platform["statements"]) == {child}


def test_a_statement_keeps_links_between_neighbours_but_stops_at_one_hop(conn):
    workspace = store.create_entity(conn, "")
    name = store.create_name(conn, "Workspace", workspace)
    bill, csv, login, other = [
        store.create_statement(conn, "state", text)
        for text in ("Bill", "Export", "Sign in", "Condition")
    ]
    store.replace_mentions(conn, csv, [name])
    condition = {"statement_id": other}
    store.insert_links(
        conn,
        [
            (bill, csv, "triggers", None),
            (login, bill, "enables", None),
            (login, csv, "requires", condition),
            (csv, other, "requires", condition),
        ],
    )

    with patch.object(
        read_models, "_load_when_tree", wraps=read_models._load_when_tree
    ) as load_tree:
        part = store.dump_neighbourhood(conn, bill)

    load_tree.assert_called_once()
    assert part is not None
    assert _ids(part["statements"]) == {bill, csv, login}
    assert _ids(part["entities"]) == {workspace}
    assert len(part["links"]) == 3
    assert {"from": bill, "to": csv, "link_type": "triggers"} in part["links"]
    assert {"from": login, "to": bill, "link_type": "enables"} in part["links"]
    assert {
        "from": login,
        "to": csv,
        "link_type": "requires",
        "when": condition,
    } in part["links"]


def test_an_unknown_focus_has_no_neighbourhood(conn):
    assert store.dump_neighbourhood(conn, "nothing") is None


def test_concepts_are_ranked_by_how_many_statements_mention_them(conn):
    workspace, invoice, export, sso = [store.create_entity(conn, "") for _ in range(4)]
    primary = store.create_name(conn, "Workspace", workspace)
    alias = store.create_name(conn, "Account", workspace)
    store.set_preferred_name(conn, workspace, primary)
    bill = store.create_name(conn, "Invoice", invoice)
    csv = store.create_name(conn, "Export", export)
    login = store.create_name(conn, "SSO", sso)
    for text, names in [
        ("Workspace account invoice", [primary, alias, bill]),
        ("Workspace SSO", [primary, login]),
        ("Export", [csv]),
    ]:
        store.replace_mentions(conn, store.create_statement(conn, "state", text), names)
    store.insert_entity_links(
        conn, [(invoice, workspace, "has"), (export, invoice, "uses")]
    )
    degrees = store.concept_degrees(conn)

    assert [(d["name"], d["statements"], d["links"]) for d in degrees] == [
        ("Workspace", 2, 1),
        ("Invoice", 1, 2),
        ("Export", 1, 1),
        ("SSO", 1, 0),
    ]


def test_the_graph_endpoints_read_the_callers_substrate(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", "off")
    store.reset_substrate()
    runtime.ctx = None
    from mycelium import embed

    monkeypatch.setattr(embed, "embed", lambda text: [0.0] * 768)
    from mycelium.http import create_app

    with TestClient(create_app()) as client:
        workspace = client.post(
            "/upsert-entity", json={"name": "Workspace", "description": ""}
        ).json()["entity_id"]
        concepts = client.get("/api/graph/concepts").json()
        assert concepts["statements"] == 0
        assert [c["name"] for c in concepts["concepts"]] == ["Workspace"]

        part = client.get("/api/graph/neighbourhood", params={"focus": workspace})
        assert part.status_code == 200
        assert _ids(part.json()["entities"]) == {workspace}
        missing = client.get("/api/graph/neighbourhood", params={"focus": "e_none"})
        assert missing.status_code == 404
