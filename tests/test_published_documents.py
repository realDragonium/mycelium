from __future__ import annotations

import json
from contextlib import closing

import pytest

from docgen_corpus import EXTERNAL, INTERNAL, _corpus
from docgen_corpus import db as db
from mycelium import (
    ask,
    audience_scope,
    docs_store,
    documentation_archive,
    drafts_store,
    published_documents,
    server,
    store,
)
from mycelium.ask.schema import Interpretation
from mycelium.ask.substrate import InProcessSubstrate
from mycelium.server import search
from settings_helpers import assume_configured_models

URL = "https://help.example/"
find = server.search_published_documents


@pytest.fixture
def drafts():
    with closing(docs_store.connect(":memory:")) as conn:
        docs_store.migrate(conn)
        drafts_store.use_connection(conn)
        try:
            yield conn
        finally:
            drafts_store.reset()


def article(
    conn,
    db,
    slug,
    *ids,
    audience=EXTERNAL,
    title="Export invoices",
    body="Download **invoices** as CSV.",
    locale="en-GB",
    **fields,
):
    run = docs_store.create_run(conn, prompt="Guide", created_by=None)
    if audience:
        profile = {
            "audience": {
                "id": audience.id,
                "name": audience.name,
                "scope": audience.scope,
            }
        }
        with conn:
            conn.execute(
                "UPDATE documentation_runs SET profile_snapshot=? WHERE id=?",
                (json.dumps(profile), run),
            )
    return docs_store.upsert_document(
        conn,
        slug=slug,
        title=title,
        body=body,
        run_id=run,
        locale=locale,
        statement_ids=list(ids),
        cited_statements={key: store.get_statement(db, key)["text"] for key in ids},
        **fields,
    )


def test_question_and_filters_use_live_content_and_citations(db, drafts):
    corpus = _corpus(db)
    doc = article(drafts, db, "exports", corpus.ready)
    assert not find("invoices")["documents"]
    report = server.record_document_publication
    report(doc, URL, 1, 0)
    article(
        drafts,
        db,
        "exports",
        corpus.requested,
        audience=INTERNAL,
        title="Worker checklist",
        body="Inspect queues.",
        updates=doc,
        expected_revision=1,
        replacing=docs_store.body_digest("Download **invoices** as CSV."),
    )
    [guide] = find(
        'How can I download a "CSV"?',
        locale="EN-gb",
        audience=EXTERNAL.id,
        statement_ids=[corpus.ready, "other"],
    )["documents"]
    assert guide == {
        "document_id": doc,
        "title": "Export invoices",
        "description": "Download invoices as CSV.",
        "locale": "en-GB",
        "url": URL,
        "revision": 1,
        "current_revision": 2,
        "audience": {"id": EXTERNAL.id, "name": EXTERNAL.name, "scope": "external"},
        "freshness": "current",
        "translation_outdated": False,
    }
    for filters in (
        {"query": "worker"},
        {"statement_ids": [corpus.requested]},
        {"statement_ids": []},
        {"audience": INTERNAL.id},
        {"locale": "fr"},
        {"query": '"(**)'},
        {"query": "unrelated", "statement_ids": [corpus.ready]},
    ):
        assert find(**filters) == {"documents": [], "truncated": False}
    store.update_statement_text(db, corpus.ready, "Invoices are available separately.")
    assert find()["documents"][0]["freshness"] == "out_of_date"
    report(doc, URL + "new", 2, 1)
    assert not find()["documents"]
    assert not find("invoices", audience=INTERNAL.id)["documents"]
    assert find("worker", audience=INTERNAL.id)["documents"][0]["url"] == URL + "new"
    assert (
        "published_documents"
        not in server.get_statements([corpus.requested])["statements"][0]
    )
    report(doc, URL, 1, 2)
    assert find("invoices")["documents"] == [guide | {"freshness": "out_of_date"}]
    report(doc, URL + "moved", 1, 3)
    assert find(statement_ids=[corpus.ready])["documents"][0]["url"] == URL + "moved"
    report(doc, None, None, 4)
    assert not find("invoices")["documents"]
    assert (
        "published_documents"
        not in server.get_statements([corpus.ready])["statements"][0]
    )


def test_statement_links_are_bounded_batched_and_never_used_as_evidence(
    db, drafts, monkeypatch
):
    corpus = _corpus(db)
    for i, audience in enumerate(
        [INTERNAL, None, EXTERNAL, EXTERNAL, EXTERNAL, EXTERNAL]
    ):
        doc = article(
            drafts, db, str(i), corpus.ready, audience=audience, title=f"Guide {i}"
        )
        server.record_document_publication(doc, URL + str(i), 1, 0)
    monkeypatch.setattr(
        search,
        "_search_statement_candidates",
        lambda *a, **k: ([(corpus.ready, 0.9)], False),
    )
    first, other, again = server.get_statements(
        [corpus.ready, corpus.sso, corpus.ready]
    )["statements"]
    assert "published_documents" not in other
    for hit in [
        first,
        again,
        *server.search_statements("export"),
        *server.grep_statements(corpus.ready)["statements"],
    ]:
        assert hit["published_documents_truncated"] == 4
        assert [p["url"] for p in hit["published_documents"]] == [
            URL + "2",
            URL + "3",
            URL + "4",
        ]
        assert all("description" not in p for p in hit["published_documents"])
    result = find(statement_ids=[corpus.ready])
    assert len(result["documents"]) == 4 and not result["truncated"]
    assert find("guide", limit=1) == {
        "documents": result["documents"][:1],
        "truncated": True,
    }
    with pytest.raises(ValueError):
        find(limit=101)
    reader = InProcessSubstrate()
    assert not reader.has("search_published_documents")
    assert (
        "published_documents"
        not in reader.call("get_statements", {"ids": [corpus.ready]})["statements"][0]
    )
    with audience_scope.applied(db, audience_scope.capture(db, EXTERNAL)):
        assert (
            "published_documents"
            not in server.get_statements([corpus.ready])["statements"][0]
        )
        with pytest.raises(PermissionError):
            find()
    assert server.get_statements([corpus.ready])["statements"][0] == first


def test_an_answer_links_the_guides_that_share_its_statements(db, drafts, monkeypatch):
    corpus = _corpus(db)
    provenance = [corpus.ready, corpus.expired]
    result = ask.Answered(
        answer="Use CSV.",
        confidence="high",
        interpretation=Interpretation(
            as_asked="CSV?", resolved_to="CSV?", reframed=False
        ),
        provenance=provenance,
    )
    assume_configured_models(monkeypatch)
    monkeypatch.setenv("MYCELIUM_ASK_TRACE_LOG", "unused")
    monkeypatch.setattr(ask, "run_ask", lambda question, *, config: result)
    compact = {"outcome": "answered", "answer": "Use CSV.", "confidence": "high"}
    assert server.ask("CSV?") == compact

    def publish(slug, *ids, **fields):
        doc = article(drafts, db, slug, *ids, **fields)
        server.record_document_publication(doc, URL + slug, 1, 0)
        return doc

    english = publish("export", *provenance)
    # The translation cites none of the answer's statements itself.
    publish(
        "exporteren",
        corpus.sso,
        title="Facturen exporteren",
        body="Download facturen als CSV.",
        locale="nl-NL",
        source_document_id=english,
        source_revision=1,
    )
    publish("staff", *provenance, audience=INTERNAL)
    publish("sign-in", corpus.sso)
    for slug in ("a", "b", "c"):
        publish(slug, corpus.ready, title=f"Guide {slug}", body="Other.")

    def links(question, **options):
        guides = server.ask(question, **options)["published_documents"]
        return [(guide["url"].removeprefix(URL), guide["locale"]) for guide in guides]

    en, nl = ("export", "en-GB"), ("exporteren", "nl-NL")
    a, b, c = ((slug, "en-GB") for slug in ("a", "b", "c"))
    assert links("How do I export invoices?") == [en, nl, a, b]
    assert links("Hoe kan ik facturen exporteren?", verbose=True) == [nl, en, a, b]
    # Between guides sharing as many statements, the question's words decide.
    assert links("guide c")[2:] == [c, a]
    result.provenance = []
    assert server.ask("CSV?") == compact


def test_backfill_and_restore_rebuild_both_indexes(db, drafts, tmp_path):
    corpus = _corpus(db)
    doc = article(drafts, db, "guide", corpus.ready)
    server.record_document_publication(doc, URL, 1, 0)
    drafts.executescript("DROP TABLE published_terms; DROP TABLE published_citations;")
    docs_store.migrate(drafts)
    docs_store.migrate(drafts)
    assert len(find("INVOICES", statement_ids=[corpus.ready])["documents"]) == 1
    documentation_archive.write(drafts, tmp_path)
    prepared = documentation_archive.prepare(tmp_path, required=True)
    documentation_archive.restore(tmp_path, prepared)
    with closing(
        docs_store.connect(tmp_path / documentation_archive.DB_NAME)
    ) as restored:
        [row] = published_documents.search(
            restored, "csv", None, None, [corpus.ready], 1
        )
        assert row["id"] == doc
    documentation_archive.restore(tmp_path, None)
    with closing(
        docs_store.connect(tmp_path / documentation_archive.DB_NAME)
    ) as restored:
        assert not restored.execute("SELECT * FROM published_terms").fetchall()
        assert not restored.execute("SELECT * FROM published_citations").fetchall()


def test_title_weight_and_citation_overlap_rank_before_slicing(db, drafts):
    corpus = _corpus(db)
    for slug, title, citations in (
        ("a", "Accounting", [corpus.ready]),
        ("b", "Invoices", [corpus.ready, corpus.expired]),
    ):
        doc = article(drafts, db, slug, *citations, title=title)
        server.record_document_publication(doc, URL + slug, 1, 0)
    for filters in (
        {"query": "Where are invoices?"},
        {"statement_ids": [corpus.ready, corpus.expired, corpus.ready]},
    ):
        result = find(**filters, limit=1)
        assert result["truncated"]
        assert [item["title"] for item in result["documents"]] == ["Invoices"]
