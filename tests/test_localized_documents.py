"""One article across locales, written and reviewed entirely through MCP."""

from __future__ import annotations

import json

import pytest

import media_samples
from audience_corpus import SECRET, _bearer, _corpus, client  # noqa: F401
from mycelium import auth, docs_store, media, model_settings, prompt_store
from test_mcp_protocol_eras import _modern, _parse


def test_external_agents_keep_translations_current(client, monkeypatch):  # noqa: F811
    client.base_url = "http://127.0.0.1:8000"
    admin = _bearer("admin")
    public, hidden, concept = _corpus(client, admin)
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    model_settings.save(
        "docgen",
        model_settings.SaveSelection(
            revision=model_settings.get("docgen").revision,
            provider="claude",
            claude_model="",
            openai_model="",
            external_agent=True,
            agent_review="agent",
        ),
        auth.LOCAL_ADMIN,
    )
    for slot, text in (
        ("guidance", "Write for integrators."),
        ("how-to", "# {Task}\n\n1. {Step}\n"),
        ("audience", "external-technical"),
        ("settings/locale", "en-GB"),
    ):
        prompt_store.save(
            prompt_store.connection(),
            type="guideline-set",
            name=f"help/{slot}",
            text=text,
        )

    def upload(locale, alt, **params):
        response = client.post(
            "/api/media",
            headers=admin,
            params={"locale": locale, "alt_text": alt, **params},
            content=media_samples.png(),
        )
        assert response.status_code == 200, response.text
        item = response.json()["id"]
        media.set_label(item, ["external-technical"], curator="curator")
        return item

    en = upload("en-GB", "Export dialog", statement_id=public)
    nl = upload("nl-NL", "Exportvenster", variant_of=en)
    writer, reviewer = _bearer("writer"), _bearer("writer")

    def call(name, *, actor=writer, **arguments):
        reply = _parse(
            _modern(
                client,
                "tools/call",
                token=actor["Authorization"],
                params={"name": name, "arguments": arguments},
            )
        )
        assert "error" not in reply, reply
        result = reply["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    def complete(run, locale, title, text, image, source_text=None):
        assert run["status"] == "waiting_for_agent" and run["locale"] == locale
        [task] = call(
            "claim_agent_task", kind="documentation", task_id=run["agent_task"]["id"]
        )["tasks"]
        assert task["subject_id"] == run["id"]
        brief = task["brief"]
        assert brief["locale"] == locale and locale in brief["instructions"]
        if source_text:
            assert source_text in brief["input"]
            if run["source_revision"] == 1:
                assert "Download a workspace CSV." not in brief["input"]
            assert en not in json.dumps(brief)
            assert brief["source_revision"] == run["source_revision"]
        read = call(
            "read_for_agent_task",
            task_id=task["id"],
            tool="get_statements",
            arguments={"ids": [public, hidden]},
        )
        assert SECRET not in json.dumps([brief, read])
        assert image in json.dumps([brief, read])
        result = {
            "title": title,
            "body": f"# {title}\n\n{text}\n\n![{title}](media:{image})",
            "statement_ids": [public],
        }
        submitted = call("submit_agent_task", task_id=task["id"], result=result)
        assert submitted["status"] == "in_review", submitted
        current = call("get_documentation_run", run_id=run["id"])["agent_task"]
        assert current["kind"] == "document_review"
        [review] = call(
            "claim_agent_task",
            actor=reviewer,
            kind=current["kind"],
            task_id=current["id"],
        )["tasks"]
        assert review["id"] == current["id"]
        assert (
            review["brief"]["locale"] == locale
            and locale in review["brief"]["instructions"]
        )
        call(
            "submit_agent_task",
            actor=reviewer,
            task_id=review["id"],
            result={
                check: {"status": "pass", "findings": []}
                for check in ("exposure", "conformance")
            },
        )
        done = call("get_documentation_run", run_id=run["id"])
        assert done["outcome"] == "document_written", done
        doc = call("get_generated_document", document_id=done["document_id"])
        assert doc["locale"] == locale and doc["body"] == result["body"]
        assert not doc["stale"]["media_changes"]
        return doc["id"]

    options = call("list_documentation", kind="options")
    assert options["default_provider"] == options["agent_review"] == "agent"
    identity = dict(
        guideline_set="help", document_type="how-to", anchor_entity_id=concept
    )
    english = complete(
        call("request_documentation", prompt="Explain exports", **identity),
        "en-GB",
        "Export",
        "Download a CSV.",
        en,
    )
    [only] = call("list_documentation", requested_locales=["EN-gb", "nl-nl"])[
        "documents"
    ]
    assert only["missing_locales"] == ["nl-NL"]
    assert (
        complete(
            call("request_documentation", prompt="Clarify", **identity),
            "en-GB",
            "Workspace export",
            "Download a workspace CSV.",
            en,
        )
        == english
    )
    dutch = complete(
        call(
            "request_documentation",
            prompt="Translate",
            source_document_id=english,
            source_revision=1,
            locale="NL-nl",
        ),
        "nl-NL",
        "Export",
        "Download een CSV.",
        nl,
        "Download a CSV.",
    )
    assert english != dutch
    for document_id, language in ((english, "en"), (dutch, "nl")):
        call(
            "record_document_publication",
            document_id=document_id,
            url=f"https://help.example/{language}/export/",
            revision=1,
            expected_publication_version=0,
        )
    duplicate = client.post(
        "/request-documentation",
        headers=writer,
        json={
            "prompt": "Duplicate",
            "locale": "nl-nl",
            "source_document_id": english,
            "source_revision": 1,
        },
    )
    assert duplicate.is_error and "already exists" in duplicate.text
    documents = call("list_documentation", requested_locales=["en-GB", "nl-NL"])[
        "documents"
    ]
    assert len(documents) == 2 and len({doc["group_id"] for doc in documents}) == 1
    assert all(
        not doc["missing_locales"] and doc["anchor_entity_id"] == concept
        for doc in documents
    )
    assert {doc["locale"]: doc["publication"]["url"] for doc in documents} == {
        "en-GB": "https://help.example/en/export/",
        "nl-NL": "https://help.example/nl/export/",
    }
    assert all(doc["publication"]["revision"] == 1 for doc in documents)
    [stale] = [doc for doc in documents if doc["translation_outdated"]]
    assert (
        stale["id"],
        stale["source_document_id"],
        stale["source_revision"],
        stale["source_current_revision"],
    ) == (dutch, english, 1, 2)
    diff = call("get_document_history", document_id=english, revision=2, diff=True)
    assert {"op": "+", "text": "Download a workspace CSV."} in diff["lines"]
    prompt_store.save(
        prompt_store.connection(),
        type="guideline-set",
        name="help/settings/locale",
        text="fr",
    )
    assert (
        complete(
            call(
                "revise_document",
                document_id=dutch,
                expected_revision=1,
                prompt="Refresh",
                source_document_id=english,
                source_revision=2,
            ),
            "nl-NL",
            "Werkruimte exporteren",
            "Download een werkruimte-CSV.",
            nl,
            "Download a workspace CSV.",
        )
        == dutch
    )
    call(
        "record_document_publication",
        document_id=english,
        url="https://help.example/en/export/",
        revision=2,
        expected_publication_version=1,
    )
    refreshed = call("get_generated_document", document_id=dutch)
    assert not refreshed["translation_outdated"]
    assert refreshed["publication"]["revision"] == 1
    assert refreshed["publication"]["url"] == "https://help.example/nl/export/"
    reader = _bearer("reader")
    [live] = call(
        "search_published_documents",
        actor=reader,
        query="Hoe download ik een CSV?",
        audience="external-technical",
        locale="NL-nl",
        statement_ids=[public],
    )["documents"]
    assert live["document_id"] == dutch
    assert live["revision"] == 1 and live["current_revision"] == 2
    assert live["translation_outdated"] and live["description"] == "Download een CSV."
    assert live["url"] == refreshed["publication"]["url"]
    [statement] = call("get_statements", actor=reader, ids=[public])["statements"]
    assert {
        guide["locale"]: guide["revision"] for guide in statement["published_documents"]
    } == {"en-GB": 2, "nl-NL": 1}
    history = call("get_document_history", document_id=dutch)["revisions"]
    assert [(r["locale"], r["revision"], r["source_revision"]) for r in history] == [
        ("nl-NL", 2, 2),
        ("nl-NL", 1, 1),
    ]
    assert (
        "Download een CSV."
        in call("get_document_history", document_id=dutch, revision=1)["body"]
    )

    def translate(locale):
        return call(
            "request_documentation",
            prompt="Translate",
            locale=locale,
            source_document_id=dutch,
            source_revision=2,
        )

    unwanted = translate("it")
    cancelled = call("cancel_documentation_run", run_id=unwanted["id"])
    assert cancelled["status"] == "nothing_written"
    assert call("get_generated_document", document_id=dutch) == refreshed

    under_review = translate("de")
    [pending] = call("claim_agent_task", kind="documentation")["tasks"]
    call(
        "read_for_agent_task",
        task_id=pending["id"],
        tool="get_statements",
        arguments={"ids": [public]},
    )
    submitted = call(
        "submit_agent_task",
        task_id=pending["id"],
        result={
            "title": "Export",
            "body": "CSV herunterladen.",
            "statement_ids": [public],
        },
    )
    assert submitted["status"] == "in_review"
    [review] = call("claim_agent_task", actor=reviewer, kind="document_review")["tasks"]
    restricted = translate("fr")
    writing = translate("es")
    [claimed] = call(
        "claim_agent_task", kind="documentation", task_id=writing["agent_task"]["id"]
    )["tasks"]
    assert claimed["subject_id"] == writing["id"]
    skipped = call("get_documentation_run", run_id=restricted["id"])["agent_task"]
    assert skipped["status"] == "waiting" and skipped["releases"] == 0
    relabelled = client.put(
        f"/api/statements/{public}/audiences",
        headers=admin,
        json={"audiences": ["internal-technical"], "reason": "Internal only"},
    )
    assert relabelled.status_code == 200
    assert not call("claim_agent_task", kind="documentation")["tasks"]
    for task, actor in [(claimed, writer), (review, reviewer)]:
        failed = call("submit_agent_task", actor=actor, task_id=task["id"], result={})
        assert failed["task_id"] == task["id"] and failed["status"] == "failed"
        assert "audience" in failed["message"]
    for run in (restricted, writing, under_review):
        refused = call("get_documentation_run", run_id=run["id"])
        assert (
            refused["outcome"] == "nothing_written" and "audience" in refused["error"]
        )


def test_unanchored_translations_keep_their_group_and_pinned_source():
    db = docs_store.connect(":memory:")
    docs_store.migrate(db)

    def create(locale, **kwargs):
        return docs_store.upsert_document(
            db, slug="api", title="API", body="API", locale=locale, **kwargs
        )

    original = create("de")
    second = create("nl", source_document_id=original, source_revision=1)
    third = create("en", source_document_id=second, source_revision=1)
    assert {row["group_id"] for row in docs_store.list_documents(db)} == {original}
    assert docs_store.get_document(db, third)["source_document_id"] == second
    with pytest.raises(ValueError, match="already exists"):
        create("NL", source_document_id=third, source_revision=1)
    with pytest.raises(ValueError, match="profile and template"):
        create(
            "fr", source_document_id=second, source_revision=1, guideline_set="other"
        )
    with pytest.raises(ValueError, match="source_revision"):
        create("fr", source_document_id=second, source_revision=2)
    other = docs_store.upsert_document(
        db, slug="elsewhere", title="Other", body="Other", locale="fr"
    )
    change = dict(
        slug="api-2",
        title="Handleiding",
        body="Nieuw",
        updates=second,
        replacing=docs_store.body_digest("API"),
        expected_revision=1,
    )
    for wrong_source in [other, second]:
        with pytest.raises(ValueError, match="another locale"):
            docs_store.upsert_document(
                db, **change, source_document_id=wrong_source, source_revision=1
            )
    docs_store.upsert_document(db, **change)
    version = docs_store.get_revision(db, second, 2)
    assert (
        version["locale"],
        version["source_document_id"],
        version["source_revision"],
    ) == ("nl", original, 1)
    assert docs_store.serialize_document(docs_store.get_document(db, third))[
        "translation_outdated"
    ]
    db.close()


def test_legacy_revisions_take_only_the_language_their_run_recorded():
    db = docs_store.connect(":memory:")
    db.executescript(
        docs_store.DOCUMENTATION_RUNS_SCHEMA
        + docs_store.GENERATED_DOCUMENTS_SCHEMA
        + docs_store.DOCUMENT_REVISIONS_SCHEMA
    )
    db.executescript("""
        CREATE UNIQUE INDEX generated_documents_anchor ON generated_documents
            (guideline_set, document_type, anchor_entity_id) WHERE anchor_entity_id IS NOT NULL;
        INSERT INTO documentation_runs (id, prompt, created_at, profile_snapshot)
            VALUES ('r', 'Write', 'now', '{"locale":"nl-nl"}'),
                   ('unknown', 'Write', 'now', '{"locale":"Dutch"}');
        INSERT INTO generated_documents
            (id, slug, title, body, created_at, updated_at, current_revision, last_run_id, anchor_entity_id)
            VALUES ('old', 'api', 'API', 'Nieuw', 'then', 'now', 2, 'r', 'concept');
        INSERT INTO generated_document_revisions
            (document_id, revision, slug, title, guideline_set, document_type, body, statement_ids, review, created_at)
            VALUES ('old', 1, 'api', 'API', '', '', 'First', '[]', '{}', 'then');
    """)
    docs_store.migrate(db)
    assert docs_store.get_run(db, "unknown")["locale"] is None
    assert docs_store.get_run(db, "r")["locale"] == "nl-NL"
    sibling = docs_store.upsert_document(
        db,
        slug="api",
        title="API",
        body="New",
        locale="en-GB",
        source_document_id="old",
        source_revision=2,
    )
    docs_store.migrate(db)
    assert docs_store.find_by_anchor(db, "", "", "concept", "nl-NL")["id"] == "old"
    assert docs_store.find_by_anchor(db, "", "", "concept", "en-GB")["id"] == sibling
    assert [
        (r["body"], r["locale"], r["group_id"])
        for r in docs_store.list_revisions(db, "old")
    ] == [("Nieuw", "nl-NL", "old"), ("First", None, "old")]
    db.close()
