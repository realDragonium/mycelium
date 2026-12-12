from __future__ import annotations

import json

import pytest

from app_helpers import _app
from mycelium import (
    auth,
    backup,
    docs_store,
    embed,
    mention_worker,
    runtime,
    server,
    store,
)
from mycelium import names_workspace as names
from mycelium.server import names_workspace as workspace_tools


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "embed", lambda text: [1.0] + [0.0] * 767)
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    store.reset_substrate()
    runtime.ctx = None
    server.init(tmp_path)
    return server


def entity(label: str) -> str:
    return server.upsert_entity(name=label, description=label + " description")[
        "entity_id"
    ]


def alias(entity_id: str, text: str) -> str:
    return server.upsert_name(text, entity_id)["name_id"]


def apply(action: names.Action) -> names.Applied:
    view = names.preview(runtime.db(), action)
    return names.apply(
        names.ApplyRequest(action=action, expected_revision=view.revision)
    )


def test_preferred_name_changes_all_readers_and_survives_backup(srv, tmp_path):
    eid = entity("Accounts")
    preferred = alias(eid, "Workspaces")
    apply(names.PreferName(kind="prefer", entity_id=eid, name_id=preferred))
    conn = runtime.db()
    assert names.concept(conn, eid).label == "Workspaces"
    assert store.list_entities(conn)[0]["primary_name"] == "Workspaces"
    assert store.substrate_dump(conn)["entities"][0]["name"] == "Workspaces"
    assert srv.get_entity(eid)["names"][0]["text"] == "Workspaces"
    assert srv.search_entities("Accounts")["entities"][0]["name"] == "Workspaces"
    archive = tmp_path / "snapshot.tar.gz"
    backup.export_substrate(tmp_path, archive)
    restored = tmp_path / "restored"
    backup.import_substrate(archive, restored)
    with store.connect(restored / "mycelium.db") as fresh:
        assert names.concept(fresh, eid).label == "Workspaces"
        assert fresh.execute("PRAGMA foreign_key_check").fetchall() == []


def test_correction_removes_old_matching_and_generates_new_plural(srv):
    eid = entity("dashboard")
    name_id = store.get_name_by_text(runtime.db(), "dashboard")["id"]
    statement_id = srv.upsert_statement(
        kind="state", text="The dashboard contains dashboards.", links=[]
    )["statement_id"]
    apply(
        names.CorrectAlias(
            kind="correct", entity_id=eid, name_id=name_id, text="workbench"
        )
    )
    mention_worker.drain(runtime.db())
    assert store.get_name_by_text(runtime.db(), "dashboard") is None
    assert store.get_name_by_text(runtime.db(), "dashboards") is None
    assert store.get_name_by_text(runtime.db(), "workbenches") is not None
    assert store.get_mentions(runtime.db(), statement_id) == []
    assert (
        store.get_statement(runtime.db(), statement_id)["text"]
        == "The dashboard contains dashboards."
    )


def test_move_and_remove_follow_generated_plural_and_clear_preference(srv):
    source = entity("dashboard")
    target = entity("Workspaces")
    name_id = store.get_name_by_text(runtime.db(), "dashboard")["id"]
    apply(names.PreferName(kind="prefer", entity_id=source, name_id=name_id))
    apply(
        names.MoveAlias(
            kind="move", entity_id=source, name_id=name_id, target_entity_id=target
        )
    )
    assert names.concept(runtime.db(), source).preferred_name_id is None
    assert store.get_name_by_text(runtime.db(), "dashboards")["entity_id"] == target
    apply(names.PreferName(kind="prefer", entity_id=target, name_id=name_id))
    apply(names.RemoveAlias(kind="remove", entity_id=target, name_id=name_id))
    assert names.concept(runtime.db(), target).label == "Workspaces"
    assert store.get_name_by_text(runtime.db(), "dashboards") is None


def test_split_leaves_source_description_and_relationships(srv):
    source = entity("Workspaces")
    moved = alias(source, "dashboard")
    other = entity("Organizations")
    store.insert_entity_links(runtime.db(), [(source, other, "belongs_to")])
    runtime.db().commit()
    result = apply(
        names.SplitConcept(
            kind="split",
            entity_id=source,
            name_ids=[moved],
            preferred_name_id=moved,
            description="A separate overview",
        )
    )
    assert result.entity_id != source
    assert names.concept(runtime.db(), result.entity_id).label == "dashboard"
    assert (
        store.get_name_by_text(runtime.db(), "dashboards")["entity_id"]
        == result.entity_id
    )
    assert store.get_entity_links_outgoing(runtime.db(), source) == [
        (other, "belongs_to")
    ]
    assert store.get_entity_links_outgoing(runtime.db(), result.entity_id) == []
    assert names.concept(runtime.db(), source).description == "Workspaces description"


def test_merge_preview_matches_applied_relationships_and_chosen_description(srv):
    source = entity("Workspaces")
    target = entity("Organizations")
    third = entity("Accounts")
    preferred = store.get_name_by_text(runtime.db(), "Workspaces")["id"]
    conn = runtime.db()
    store.insert_entity_links(
        conn, [(source, target, "related_to"), (source, third, "belongs_to")]
    )
    store.insert_entity_links(conn, [(target, third, "belongs_to")])
    conn.commit()
    action = names.MergeConcepts(
        kind="merge",
        entity_id=source,
        target_entity_id=target,
        preferred_name_id=preferred,
        description="Chosen description",
    )
    for anchor in (source, target):
        docs_store.upsert_document(
            runtime.drafts_db(),
            slug=anchor,
            title=anchor,
            body="",
            guideline_set="kb",
            document_type="how-to",
            anchor_entity_id=anchor,
        )
    view = names.preview(conn, action)
    result = apply(action)
    assert result.entity_id == target
    assert result.documents_unanchored == 1
    assert store.get_entity_by_id(conn, source) is None
    assert names.concept(conn, target).label == "Workspaces"
    assert names.concept(conn, target).description == "Chosen description"
    assert names.detail(conn, target).relationships == view.relationships_after
    history = names.detail(conn, target).history
    assert any(
        json.loads(row.context_json or "{}").get("vocabulary_action", {}).get("kind")
        == "merge"
        for row in history
    )


@pytest.mark.parametrize("changed", ["alias", "statement", "relationship"])
def test_stale_preview_refuses_changes_atomically(srv, changed):
    eid = entity("Workspaces")
    action = names.AddAlias(kind="add", entity_id=eid, text="Projects")
    view = names.preview(runtime.db(), action)
    if changed == "alias":
        alias(eid, "Teams")
    elif changed == "statement":
        srv.upsert_statement(
            kind="state", text="Projects contain workspaces.", links=[]
        )
    else:
        target = entity("Accounts")
        store.insert_entity_links(runtime.db(), [(eid, target, "belongs_to")])
        runtime.db().commit()
    with pytest.raises(names.Conflict):
        names.apply(names.ApplyRequest(action=action, expected_revision=view.revision))
    assert store.get_name_by_text(runtime.db(), "Projects") is None


def test_generated_names_cannot_be_independently_edited(srv):
    eid = entity("dashboard")
    generated = store.get_name_by_text(runtime.db(), "dashboards")["id"]
    for action in [
        names.RemoveAlias(kind="remove", entity_id=eid, name_id=generated),
        names.PreferName(kind="prefer", entity_id=eid, name_id=generated),
    ]:
        with pytest.raises(ValueError, match="source name"):
            names.preview(runtime.db(), action)


def test_ambiguous_short_names_remain_visible_as_candidates(srv):
    eid = entity("SSO")
    sid = srv.upsert_statement(
        kind="state", text="SSO is required for administrators.", links=[]
    )["statement_id"]
    detail = names.detail(runtime.db(), eid)
    assert detail.example_count == 1
    assert detail.examples[0].id == sid


@pytest.mark.parametrize("role", ["reader", "drafter"])
def test_writer_authorization_enforced_for_preview_and_apply(
    tmp_path, monkeypatch, role
):
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "names-workspace-test-secret")
    with _app(tmp_path, monkeypatch, auth_mode="on") as client:
        user_id = auth.create_user(
            runtime.auth_db(), name=role, role=role, type="human"
        )
        token, _ = auth.issue_token(
            runtime.auth_db(), user_id=user_id, name=role, scope=role
        )
        runtime.auth_db().commit()
        headers = {"Authorization": f"Bearer {token}"}
        assert (
            client.get("/api/names-workspace", headers=headers).json()["can_write"]
            is False
        )
        action = {"kind": "add", "entity_id": "ent_missing", "text": "Denied"}
        assert (
            client.post(
                "/api/names-workspace/preview", json={"action": action}, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/names-workspace/apply",
                json={"action": action, "expected_revision": "x"},
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/names-workspace/duplicates/dismiss",
                json={"a_entity_id": "ent_a", "b_entity_id": "ent_b"},
                headers=headers,
            ).status_code
            == 403
        )


def test_http_dismisses_duplicate_pairs_between_existing_concepts(
    tmp_path, monkeypatch
):
    with _app(tmp_path, monkeypatch) as client:
        a, b = (
            client.post(
                "/upsert-entity", json={"name": label, "description": ""}
            ).json()["entity_id"]
            for label in ("Answer-Type", "answer type")
        )
        assert client.post("/find-entity-duplicates", json={}).json()["total"] == 1
        dismiss = "/api/names-workspace/duplicates/dismiss"
        missing = {"a_entity_id": a, "b_entity_id": "ent_missing"}
        assert client.post(dismiss, json=missing).status_code == 400
        pair = {"a_entity_id": b, "b_entity_id": a}
        assert client.post(dismiss, json=pair).status_code == 204
        assert client.post("/find-entity-duplicates", json={}).json() == {
            "candidates": [],
            "total": 0,
        }

        dismissed = client.get("/api/names-workspace/duplicates/dismissed").json()
        assert [
            (item["a_entity_id"], item["b_entity_id"])
            for item in dismissed["dismissed"]
        ] == [tuple(sorted((a, b)))]
        restore = "/api/names-workspace/duplicates/restore"
        assert client.post(restore, json=pair).status_code == 204
        assert client.get("/api/names-workspace/duplicates/dismissed").json() == {
            "dismissed": []
        }
        assert client.post("/find-entity-duplicates", json={}).json()["total"] == 1


def test_http_applies_only_previewed_revision_and_validates_action(
    tmp_path, monkeypatch
):
    with _app(tmp_path, monkeypatch) as client:
        eid = client.post(
            "/upsert-entity", json={"name": "Accounts", "description": ""}
        ).json()["entity_id"]
        action = {"kind": "add", "entity_id": eid, "text": "Workspaces"}
        preview = client.post("/api/names-workspace/preview", json={"action": action})
        assert preview.status_code == 200
        body = {"action": action, "expected_revision": preview.json()["revision"]}
        assert client.post("/api/names-workspace/apply", json=body).status_code == 200
        assert client.post("/api/names-workspace/apply", json=body).status_code == 409
        assert (
            client.post(
                "/api/names-workspace/preview", json={"action": {**action, "text": " "}}
            ).status_code
            == 422
        )
        assert (
            client.get("/api/names-workspace?q=workspace").json()["entities"][0]["id"]
            == eid
        )


@pytest.mark.parametrize("operation", ["move", "correct"])
def test_changed_alias_does_not_transfer_historical_approval(srv, operation):
    from mycelium import mention_candidates

    source = entity("Single sign-on")
    target = entity("Accounts")
    name_id = alias(source, "SSO")
    statement_id = srv.upsert_statement(
        kind="state", text="SSO and API are enabled.", links=[]
    )["statement_id"]
    conn = runtime.db()
    conn.execute(
        "INSERT INTO pending_mentions (statement_id, name_id, created_at, approved_at) VALUES (?, ?, 'old', 'old')",
        (statement_id, name_id),
    )
    conn.commit()
    assert (
        mention_candidates.find_candidates(conn, source).matches[0].match == "approved"
    )
    if operation == "move":
        apply(
            names.MoveAlias(
                kind="move", entity_id=source, name_id=name_id, target_entity_id=target
            )
        )
        changed_entity = target
    else:
        apply(
            names.CorrectAlias(
                kind="correct", entity_id=source, name_id=name_id, text="API"
            )
        )
        changed_entity = source
    mention_worker.drain(conn)
    assert (
        mention_candidates.find_candidates(conn, changed_entity).matches[0].match
        == "possible"
    )
    assert (
        conn.execute(
            "SELECT * FROM pending_mentions WHERE name_id = ?", (name_id,)
        ).fetchall()
        == []
    )
    archived = conn.execute(
        "SELECT before_json FROM history.history_events WHERE target_kind = 'mention_decision'"
    ).fetchone()
    assert json.loads(archived["before_json"])["approved_at"] == "old"


def test_alias_addition_preserves_display_name_and_replacement_is_stable(srv):
    eid = entity("Identity gateway")
    assert names.concept(runtime.db(), eid).label == "Identity gateway"
    apply(names.AddAlias(kind="add", entity_id=eid, text="Authentication hub"))
    assert names.concept(runtime.db(), eid).label == "Identity gateway"
    preferred = names.concept(runtime.db(), eid).preferred_name_id
    apply(names.RemoveAlias(kind="remove", entity_id=eid, name_id=preferred))
    assert names.concept(runtime.db(), eid).label == "Authentication hub"
    apply(names.AddAlias(kind="add", entity_id=eid, text="Account login"))
    assert names.concept(runtime.db(), eid).label == "Authentication hub"


def test_case_only_correction_retains_generated_plural_identity_and_approval(srv):
    eid = entity("API")
    conn = runtime.db()
    name_id = store.get_name_by_text(conn, "API")["id"]
    plural_id = store.get_name_by_text(conn, "APIs")["id"]
    statement_id = srv.upsert_statement(
        kind="state", text="APIs are enabled.", links=[]
    )["statement_id"]
    conn.execute(
        "INSERT INTO pending_mentions (statement_id, name_id, created_at, approved_at) VALUES (?, ?, 'old', 'old')",
        (statement_id, plural_id),
    )
    conn.commit()
    apply(
        names.CorrectAlias(kind="correct", entity_id=eid, name_id=name_id, text="api")
    )
    assert store.get_name_by_text(conn, "apis")["id"] == plural_id
    assert (
        conn.execute(
            "SELECT approved_at FROM pending_mentions WHERE name_id = ?", (plural_id,)
        ).fetchone()[0]
        == "old"
    )


def test_writer_capabilities_and_preview_enforce_admin_actions(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "names-workspace-test-secret")
    with _app(tmp_path, monkeypatch, auth_mode="on") as client:
        user_id = auth.create_user(
            runtime.auth_db(), name="Writer", role="writer", type="human"
        )
        token, _ = auth.issue_token(
            runtime.auth_db(), user_id=user_id, name="Writer", scope="writer"
        )
        runtime.auth_db().commit()
        headers = {"Authorization": f"Bearer {token}"}
        capabilities = client.get("/api/names-workspace", headers=headers).json()
        assert capabilities["can_write"]
        assert capabilities["allowed_actions"] == [
            "add",
            "correct",
            "prefer",
            "move",
            "split",
        ]
        for action in [
            {"kind": "remove", "entity_id": "ent_missing", "name_id": "nam_missing"},
            {
                "kind": "merge",
                "entity_id": "ent_missing",
                "target_entity_id": "ent_target",
                "preferred_name_id": "nam_missing",
                "description": "",
            },
        ]:
            assert (
                client.post(
                    "/api/names-workspace/preview",
                    json={"action": action},
                    headers=headers,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/names-workspace/apply",
                    json={"action": action, "expected_revision": "x"},
                    headers=headers,
                ).status_code
                == 403
            )


@pytest.mark.parametrize("selection", ["legacy_fallback", "replacement"])
def test_preferred_name_selection_matches_existing_nocase_order(selection):
    conn = store.connect(":memory:")
    try:
        store.migrate(conn)
        conn.execute(
            "INSERT INTO entities (id, description) VALUES ('ent_fruit', 'Fruit')"
        )
        conn.executemany(
            "INSERT INTO names (id, text, entity_id) VALUES (?, ?, 'ent_fruit')",
            [("nam_banana", "Banana"), ("nam_apple", "apple")],
        )
        previous_label = conn.execute("SELECT MIN(text) FROM names").fetchone()[0]
        assert previous_label == "apple"
        store.ensure_preferred_name(
            conn, "ent_fruit", preserve_fallback=selection == "legacy_fallback"
        )
        assert (
            store.get_entity_by_id(conn, "ent_fruit")["preferred_name_id"]
            == "nam_apple"
        )
        assert names.concept(conn, "ent_fruit").label == previous_label
        assert store.substrate_dump(conn)["entities"][0]["name"] == previous_label
    finally:
        conn.close()


def test_agents_edit_names_with_the_workspace_rules(srv):
    invoices = entity("Invoice")
    bills = entity("Bill")
    merge = names.MergeConcepts(
        kind="merge",
        entity_id=bills,
        target_entity_id=invoices,
        preferred_name_id=names.concept(runtime.db(), invoices).names[0].id,
        description="A request for payment.",
    )
    preview = workspace_tools.Preview(action="preview", change=merge)

    def as_(role: str):
        principal = auth.Principal(id=role, name=role, role=role, type="human")
        return auth.current_principal.set(principal)

    for role in ("drafter", "writer"):
        token = as_(role)
        try:
            with pytest.raises(auth.RoleRequired):
                server.edit_names(preview)
        finally:
            auth.current_principal.reset(token)
    token = as_("admin")
    try:
        revision = server.edit_names(preview)["revision"]
        applied = server.edit_names(
            workspace_tools.Apply(
                action="apply", change=merge, expected_revision=str(revision)
            )
        )
    finally:
        auth.current_principal.reset(token)

    assert applied["entity_id"] == invoices
    assert store.get_entity_by_id(runtime.db(), bills) is None
