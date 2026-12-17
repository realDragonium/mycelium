"""External deployment reports are independent of document edits and PRs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from mycelium import docs_store, drafts_store, errors, server

URL = "https://help.example/guide?lang=en#setup"


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(docs_store.connect(":memory:")) as conn:
        docs_store.migrate(conn)
        drafts_store.use_connection(conn)
        try:
            yield conn
        finally:
            drafts_store.reset()


def _run(conn: sqlite3.Connection, scope: str) -> str:
    run = docs_store.create_run(conn, prompt="Write a guide", created_by=None)
    audience = {"id": scope, "name": scope.title(), "scope": scope}
    with conn:
        conn.execute(
            "UPDATE documentation_runs SET profile_snapshot = ? WHERE id = ?",
            (json.dumps({"audience": audience}), run),
        )
    return run


@pytest.fixture
def revised(db) -> str:
    doc = docs_store.upsert_document(
        db, slug="guide", title="Guide", body="First", run_id=_run(db, "internal")
    )
    assert server.get_generated_document(doc)["publication"] is None
    saved = server.record_document_publication(doc, URL, 1, 0)
    assert saved["publication_version"] == 1
    assert server.record_document_publication(doc, URL, 1, 0) == saved
    docs_store.upsert_document(
        db,
        slug="guide",
        title="Guide",
        body="Second",
        updates=doc,
        replacing=docs_store.body_digest("First"),
        expected_revision=1,
        run_id=_run(db, "external"),
    )
    return doc


def test_newer_draft_keeps_the_live_revision_and_its_own_audience(revised):
    (summary,) = server.list_generated_documents()["documents"]
    for row in (summary, server.get_generated_document(revised)):
        assert row["publication"] == {
            "url": URL,
            "revision": 1,
            "audience": {"id": "internal", "name": "Internal", "scope": "internal"},
        }
        assert row["audience"]["scope"] == "external"
        assert row["current_revision"] == 2
        assert row["publication_version"] == 1
        assert row["published_revision"] is None


def test_reports_and_revision_numbers_belong_to_one_document(db, revised):
    other = docs_store.upsert_document(db, slug="other", title="Other", body="Other")
    with pytest.raises(ValueError, match="revision not found"):
        server.record_document_publication(other, URL, 2, 0)
    other_url = "https://help.example/other"
    server.record_document_publication(other, other_url, 1, 0)

    server.record_document_publication(revised, None, None, 1)
    assert server.get_generated_document(other)["publication"]["url"] == other_url


def test_rollback_move_and_withdrawal_resist_delayed_retries(revised):
    moved = "https://help.example/moved"
    report = server.record_document_publication
    report(revised, moved, 2, 1)
    rollback = report(revised, moved, 1, 2)
    assert rollback["publication"]["revision"] == 1
    assert rollback["publication"]["url"] == moved
    assert report(revised, URL, 1, 3)["publication_version"] == 4
    withdrawn = report(revised, None, None, 4)
    assert withdrawn["publication"] is None
    assert report(revised, None, None, 4) == withdrawn
    with pytest.raises(errors.Conflict):
        report(revised, URL, 1, 0)
    assert server.get_generated_document(revised)["publication"] is None


def test_github_merge_never_implies_a_deployment(db):
    doc = docs_store.upsert_document(db, slug="guide", title="Guide", body="First")
    docs_store.record_delivery(
        db,
        doc,
        destination="docs",
        path="guide.md",
        target="{}",
        binding="approved",
        content_revision="sha",
        reference="https://github.com/example/docs/pull/1",
        revision=1,
        pull_request_number=1,
    )
    assert server.get_generated_document(doc)["publication"] is None
    docs_store.record_pull_request_state(db, doc, 1, "merged")
    docs_store.migrate(db)
    merged = server.get_generated_document(doc)
    assert merged["delivery_status"] == "merged"
    assert merged["publication"] is None
    server.record_document_publication(doc, URL, 1, 0)
    assert server.get_generated_document(doc)["pull_request"] == merged["pull_request"]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/relative",
        "javascript:alert(1)",
        "file:///tmp/test",
        "https:///page",
        "https://user:password@help.example/",
        "https://help.example:99999/",
        "https://help.example/a b",
        "https://help.example/\nother",
    ],
)
def test_bad_url_leaves_existing_publication_alone(db, url):
    doc = docs_store.upsert_document(db, slug="guide", title="Guide", body="First")
    saved = server.record_document_publication(doc, URL, 1, 0)
    with pytest.raises(ValueError, match="URL"):
        server.record_document_publication(doc, url, 1, 1)
    assert server.get_generated_document(doc)["publication"] == saved["publication"]


def test_missing_document_and_incomplete_or_invalid_reports_are_refused(db):
    doc = docs_store.upsert_document(db, slug="guide", title="Guide", body="First")
    with pytest.raises(ValueError, match="document not found"):
        server.record_document_publication("unknown", None, None, 0)
    for url, revision in [(None, 1), (URL, None), (URL, 0), (URL, 2**64)]:
        with pytest.raises(ValueError, match="revision"):
            server.record_document_publication(doc, url, revision, 0)
    assert server.get_generated_document(doc)["publication_version"] == 0
