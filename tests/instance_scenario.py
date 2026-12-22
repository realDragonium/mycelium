"""A small, realistic instance that puts rows in every table worth keeping.

Shared by the backup round-trip tests and the migration-fixture capture
script (`scripts/capture_migration_fixture.py`), so the data a migration
fixture freezes is the data a backup must carry.

Substrate writes go through the server's tools so derived rows (mentions,
plurals, vector ids, history, condition trees) appear the way production
writes them. Rows only reachable through model-driven flows (reviews,
applications, documentation runs) are written through their
stores directly.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path

import numpy as np

from mycelium import runtime

STATEMENTS = {
    "submit": ("event", "A user submits the Login form."),
    "session": ("event", "The server issues a Session token."),
    "locked": ("state", "The account is locked."),
    "expiry": ("rule", "A Session token expires after twelve hours."),
}


def embed(text: str) -> list[float]:
    """Deterministic per-text vector: identical text scores cosine 1.0."""
    seed = zlib.crc32(text.encode()) & 0xFFFFFFFF
    return np.random.default_rng(seed).standard_normal(768).astype(np.float32).tolist()


def populate(data_dir: Path) -> dict[str, str]:
    """Start a server on `data_dir` and write the scenario; return its ids
    and the raw MCP token it minted.

    The caller stubs `embed.embed` with `embed` and disables phrasing checks;
    the server stays initialized on `data_dir` afterwards.
    """
    from mycelium import server

    runtime.ctx = None
    server.init(data_dir)
    ids = _substrate(server)
    _vocabulary(server)
    ids["token"] = _auth(data_dir)
    _drafts(data_dir, ids)
    _documentation(data_dir)
    _prompts(data_dir)
    _github(data_dir)
    _media(ids)
    return ids


def _substrate(server) -> dict[str, str]:
    login = server.upsert_entity(name="Login", description="Signing in.")["entity_id"]
    session = server.upsert_entity(
        name="Session", description="An authenticated visit."
    )["entity_id"]
    server.upsert_name(text="Sign-in", entity_id=login)
    server.add_entity_links(
        [{"from_entity_id": login, "to_entity_id": session, "link_type": "contains"}]
    )
    ids = {"login": login, "session_entity": session}
    for key, (kind, text) in STATEMENTS.items():
        ids[key] = server.upsert_statement(kind=kind, text=text, links=[])[
            "statement_id"
        ]
    _systems(server, ids)
    server.add_links(
        [
            {
                "from_id": ids["submit"],
                "to_id": ids["session"],
                "link_type": "triggers",
                "when": {"op": "not", "of": [{"statement_id": ids["locked"]}]},
            }
        ]
    )
    server.report_knowledge_gap(text="How long does a locked account stay locked?")
    db = runtime.db()
    from mycelium import store

    store.create_knowledge_gap(
        db,
        "Draft drf_fixture contradicted the session expiry rule.",
        draft_id="drf_fixture",
        statement_id=ids["expiry"],
    )
    name = db.execute("SELECT id FROM names WHERE text = 'Sign-in'").fetchone()
    db.execute(
        "INSERT INTO pending_mentions (statement_id, name_id, created_at, "
        "approved_at, approved_by) VALUES (?, ?, '2026-08-01', '2026-08-01', "
        "'curator')",
        (ids["submit"], name["id"]),
    )
    db.execute(
        "INSERT INTO mention_recompute_queue (scan_text, enqueued_at) "
        "VALUES ('sign-in', '2026-08-01T00:00:00Z')"
    )
    db.execute(
        "INSERT INTO entity_duplicate_dismissals VALUES (?, ?, '2026-08-01', NULL)",
        sorted((login, session)),
    )
    db.execute(
        "INSERT INTO statement_audience_labels (statement_id, audiences, source, "
        "reason, model, cost_usd, labelled_at, labelled_by) "
        "VALUES (?, '[\"external-technical\"]', "
        "'curator', 'Integrators configure this.', NULL, NULL, "
        "'2026-08-01T00:00:00Z', 'curator')",
        (ids["expiry"],),
    )
    db.execute(
        "UPDATE statement_audience_labels SET text_changed_at = "
        "'2026-08-02T00:00:00Z' WHERE statement_id = ?",
        (ids["expiry"],),
    )
    db.execute(
        "INSERT INTO statement_audience_labels (statement_id, audiences, "
        "source, reason, model, cost_usd, labelled_at, labelled_by, pending, "
        'decisions) VALUES (?, \'["internal-technical", '
        "\"external-technical\"]', 'ai', 'Users see this.', 'scenario-model', "
        "0.0001, '2026-08-01T00:00:00Z', NULL, "
        '\'["external-non-technical"]\', \'{"external-technical": '
        '{"at": "2026-08-02T00:00:00Z", "by": "curator", '
        '"decision": "confirmed"}}\')',
        (ids["submit"],),
    )
    db.execute(
        "UPDATE statement_audience_labels SET narrowed = ? WHERE statement_id = ?",
        (
            '{"previous": ["external-non-technical"], '
            '"lost": ["external-non-technical"], '
            '"reason": "The new text names an internal service."}',
            ids["submit"],
        ),
    )
    db.execute(
        "UPDATE statement_audience_labels SET kept_on_edit = ? WHERE statement_id = ?",
        (
            '{"audiences": ["external-technical"], '
            '"old_text": "A user submits the sign-in form.", '
            '"at": "2026-08-03T00:00:00Z"}',
            ids["submit"],
        ),
    )
    db.execute(
        "INSERT INTO audience_label_queue (statement_id, enqueued_at, "
        "previous) VALUES (?, '2026-08-03T00:00:00Z', ?) "
        "ON CONFLICT (statement_id) DO UPDATE SET previous = excluded.previous",
        (
            ids["locked"],
            '{"text": "The account is disabled.", '
            '"audiences": ["external-non-technical"], '
            '"reason": "Users see this.", '
            '"confirmed": {"external-non-technical": {"decision": '
            '"confirmed", "by": "curator", "at": "2026-08-02T00:00:00Z"}}, '
            '"confirmed_text": "The account is disabled."}',
        ),
    )
    db.execute(
        "INSERT INTO curation_attempts SELECT id, text, ?, "
        "'2026-08-01T00:00:00Z', 'scenario-agent', 'no_link', "
        "'Nothing in the code relates it.', NULL FROM statements WHERE id = ?",
        (f'["{ids["expiry"]}"]', ids["submit"]),
    )
    db.execute(
        "INSERT INTO automation_stops VALUES "
        "('connect', ?, 'A user submits the Login form.', 3, 1, "
        "'The connect run did not inspect the statement.', "
        "'2026-08-03T00:00:00Z')",
        (ids["submit"],),
    )
    db.execute(
        "INSERT INTO reviewed_draft_applications VALUES "
        "('app_scenario', 'drf_scenario', 'rev_scenario', "
        "'2026-08-01T00:00:00Z', '{}')"
    )
    db.commit()
    return ids


def _systems(server, ids: dict[str, str]) -> None:
    """A step in another platform."""
    ids["paylark"] = server.upsert_entity(
        name="Paylark", description="A payment platform."
    )["entity_id"]
    ids["signing_secret"] = server.upsert_statement(
        kind="action",
        text="Copy the signing secret from the Paylark Webhooks page.",
        links=[],
        system=ids["paylark"],
    )["statement_id"]


def _vocabulary(server) -> None:
    server.upsert_link_type_alias(link_type="triggers", alias="sets off")


def _auth(data_dir: Path) -> str:
    from mycelium import auth, auth_store

    with closing(auth_store.connect(data_dir / "mycelium-auth.db")) as conn:
        admin = auth.create_user(
            conn, name="Ada", role="admin", type="human", email="ada@example.com"
        )
        token, _ = auth.issue_token(conn, user_id=admin, name="laptop", scope="writer")
        auth.create_invite(
            conn, email="bea@example.com", role="writer", invited_by=admin
        )
        conn.execute(
            "INSERT INTO oauth_clients (client_id, client_name, redirect_uris, "
            "created_at) VALUES ('client-1', 'Claude', '[\"http://localhost/cb\"]', "
            "'2026-08-01T00:00:00Z')"
        )
        _, grant = auth.issue_token(
            conn, user_id=admin, name="OAuth: Claude", scope="admin"
        )
        conn.execute(
            "UPDATE mcp_tokens SET client_id = 'client-1', "
            "expires_at = '2026-08-01T01:00:00+00:00' WHERE id = ?",
            (grant,),
        )
        conn.execute(
            "INSERT INTO oauth_refresh_tokens (hash, token_id, created_at, "
            "expires_at) VALUES (?, ?, '2026-08-01T00:00:00+00:00', "
            "'2026-08-31T00:00:00+00:00')",
            (auth.hash_token("mycr_scenario"), grant),
        )
        conn.commit()
    return token


def _drafts(data_dir: Path, ids: dict[str, str]) -> None:
    from mycelium import drafts_store

    with closing(drafts_store.connect(data_dir / "mycelium-drafts.db")) as conn:
        draft = drafts_store.create_draft(
            conn, created_by="local-admin", session_id="s1", title="Lockout"
        )
        drafts_store.add_op(
            conn,
            draft_id=draft,
            kind="upsert_statement",
            payload={"kind": "state", "text": "The account is unlocked.", "links": []},
            created_by="local-admin",
        )
        review = drafts_store.create_review(
            conn,
            draft_id=draft,
            outcome="accepted",
            rationale="Consistent with existing knowledge.",
            draft_revision=1,
            preconditions=[],
            unresolved_questions=[],
            reviewed_by="reviewer",
        )
        application = drafts_store.claim_application(
            conn, draft_id=draft, review_id=review, claimed_by="reviewer"
        )
        drafts_store.finish_application(
            conn, application, status="committed", result={"applied": 1}
        )
        drafts_store.record_decision(
            conn,
            draft,
            "approved",
            drafts_store.decision_note("reviewer", reason="Matches the code."),
        )
        _review_run(conn, draft)
        _ai_usage(conn, draft)
        conn.execute(
            """INSERT INTO ingest_runs(id, status, draft_id, created_at, updated_at, title, summary)
               VALUES ('ing_example', 'done', ?, datetime('now'), datetime('now'), 'Release notes',
                  '{"proposed":1,"compared":2,"duplicates":1,"warnings":{}}')""",
            (draft,),
        )
        conn.commit()


def _review_run(conn: sqlite3.Connection, draft: str) -> None:
    from mycelium import draft_review_store

    run = draft_review_store.new(draft, "review-only", 1)
    run.status = "completed"
    run.label = "good"
    run.rationale = "Fits the graph."
    draft_review_store.save(conn, run)


def _ai_usage(conn: sqlite3.Connection, draft: str) -> None:
    from mycelium import ai_usage
    from mycelium.ai import Usage, usage

    ai_usage.record(
        conn,
        usage.Call(
            action="draft_review",
            provider="claude",
            model="claude-sonnet-5-5",
            usage=Usage(input_tokens=1200, output_tokens=300),
            duration_ms=4100,
            ok=True,
            run_id=None,
            draft_id=draft,
        ),
    )


def _documentation(data_dir: Path) -> None:
    from mycelium import docs_store, website_pages

    with closing(docs_store.connect(data_dir / "mycelium-drafts.db")) as conn:
        run = docs_store.create_run(
            conn, prompt="Explain sign-in", created_by="ada", locale="en-GB"
        )
        document = docs_store.upsert_document(
            conn,
            slug="sign-in",
            locale="en-GB",
            title="Sign-in",
            body="How to sign in.",
            run_id=run,
            anchor_entity_id="ent_sign_in",
            statement_ids=["stm_sign_in"],
            cited_statements={"stm_sign_in": "A user signs in."},
        )
        docs_store.record_publication(
            conn, document, "https://help.example/sign-in", 1, 0
        )
        website_pages.set_page(
            conn, document, "account/sign-in", "How do I sign in?", 1, 0
        )
        docs_store.record_delivery(
            conn,
            document,
            destination="docs",
            binding="approved",
            target=json.dumps(
                {
                    "host": "github.com",
                    "owner": "example",
                    "repo": "docs",
                    "base_branch": "main",
                }
            ),
            path="docs/sign-in.md",
            reference="https://github.com/example/docs/pull/1",
            content_revision="sha",
            revision=1,
            pull_request_number=1,
        )
        docs_store.finish_run(
            conn, run, outcome="document_written", document_id=document
        )
        docs_store.upsert_document(
            conn,
            slug="aanmelden",
            title="Aanmelden",
            body="Zo meld je je aan.",
            locale="nl-NL",
            source_document_id=document,
            source_revision=1,
        )
        _documentation_plans(conn, run)
        _document_maintenance(conn, document, run)
        _agent_tasks(conn, run)


def _agent_tasks(conn, run: str) -> None:
    from mycelium import agent_tasks

    agent_tasks.create(
        conn,
        "documentation",
        subject_id=run,
        state={"reader": "ada"},
        brief={"instructions": "Write the page.", "input": "Sign-in"},
    )


def _document_maintenance(conn, document: str, run: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO document_maintenance (document_id, revision, guideline_set, "
            "changes, changed_at, action, acted_at, run_id, delivery) "
            "VALUES (?, 1, 'kb-authoring', '[]', '2026-01-01T00:00:00.000Z', "
            "'auto-revise', '2026-01-01T00:30:00.000Z', ?, 'published')",
            (document, run),
        )


def _documentation_plans(conn, run: str) -> None:
    from mycelium import doc_plans

    plan = doc_plans.create_plan(
        conn,
        guideline_set="kb-authoring",
        audience_id="external-technical",
        created_by="ada",
        provider="claude",
        model="claude-sonnet-4-6",
    )
    item = doc_plans.Item(
        key="create:how-to:title:reset-a-password",
        action="create",
        title="Reset a password",
        document_type="how-to",
        anchor_entity_id=None,
        document_id=None,
        rationale="Users forget passwords.",
        priority="high",
        statement_ids=("stm_sign_in",),
    )
    doc_plans.finish_plan(conn, plan, items=[item], summary={"cost_usd": 0.01})
    [row] = doc_plans.items(conn, plan)
    doc_plans.claim(conn, str(row["id"]), "ada")
    doc_plans.record_run(conn, str(row["id"]), run)
    doc_plans.dismiss(conn, "kb-authoring", "create:reference:title:sso", "SSO", "ada")
    automatic = doc_plans.create_plan(
        conn,
        guideline_set="kb-authoring",
        audience_id="external-technical",
        created_by=None,
        provider="claude",
        model="claude-sonnet-4-6",
        automatic=True,
    )
    doc_plans.finish_plan(
        conn, automatic, summary={"uncovered": ["stm_sign_in"], "proposed": 0}
    )
    doc_plans.dismiss(conn, "kb-authoring", "statement:stm_sso", "stm_sso", "ada")


def _prompts(data_dir: Path) -> None:
    from mycelium import prompt_store, site_settings

    with closing(prompt_store.connect(data_dir / "mycelium-prompts.db")) as conn:
        prompt_store.save(conn, type="doctrine", name="ingest", text="Operator edit.")
        site = site_settings.Destination(
            name="Help",
            provider="aws",
            connection=site_settings.AWS,
            bucket="example-help",
            region="us-east-1",
            public_url="https://help.example",
            profile="external-guides",
            renderer="native",
        )
        site_settings.write(
            conn, site_settings.Settings(revision=3, destinations=[site])
        )


def _github(data_dir: Path) -> None:
    from mycelium import github_connections, github_credentials, prompt_store

    with closing(prompt_store.connect(data_dir / "mycelium-prompts.db")) as conn:
        conn.execute(
            "INSERT INTO github_credential_bindings VALUES ('docs', ?)",
            (github_credentials.Binding(token_env="DOCS_TOKEN").model_dump_json(),),
        )
        connection = github_connections.Connection(
            app_id=1, installation_id=2, repository_id=3, owner="example", repo="docs"
        )
        conn.execute(
            "INSERT INTO github_app_connections VALUES (?, ?)",
            (connection.name, connection.model_dump_json()),
        )
        conn.commit()


def _media(ids: dict[str, str]) -> None:
    import media_samples
    from mycelium import media

    item = media.create(
        media_samples.png(),
        media.Details(alt_text="The sign-in form", caption="Signing in", locale="en"),
        origin="uploaded",
        actor="curator",
        attach=[("statement", ids["submit"])],
    )
    media.set_label(item.id, ["external-technical"], curator="curator")
    media.create(
        media_samples.png(colour=1),
        media.Details(alt_text="Het aanmeldformulier", locale="nl"),
        origin="uploaded",
        actor="curator",
        variant_of=item.id,
    )
