"""Public release checks are stricter than the offline download."""

import hashlib

import pytest

import media_samples
from docgen_corpus import EXTERNAL, INTERNAL, _corpus, db  # noqa: F401
from mycelium import (
    audiences,
    doc_runs,
    docs_store,
    documentation_profiles,
    drafts_store,
    media,
    media_bytes,
    media_store,
    prompt_store,
)
from mycelium.docgen import flows, reads, site
from mycelium.docgen.schema import StoredFlow

PROFILE = "help"
TEMPLATE = "how-to"
REQUESTED = "A member requests a workspace export."


def _audience(audience):
    prompt_store.save(
        prompt_store.connection(),
        type="guideline-set",
        name=f"{PROFILE}/audience",
        text=audience.id,
    )


@pytest.fixture
def library(db, tmp_path):  # noqa: F811
    docs = docs_store.connect(tmp_path / "drafts.db")
    docs_store.migrate(docs)
    drafts_store.use_connection(docs)
    prompts = prompt_store.connect(tmp_path / "prompts.db")
    prompt_store.migrate(prompts)
    prompt_store.use_connection(prompts)
    audiences.seed(prompts)
    prompt_store.save(
        prompts, type="guideline-set", name=f"{PROFILE}/{TEMPLATE}", text="A guide."
    )
    _audience(EXTERNAL)
    items = media_store.connect(":memory:")
    media_store.migrate(items)
    media_store.use_connection(items)
    media_store.use_blobs(media_bytes.MemoryBlobs())
    try:
        yield _corpus(db)
    finally:
        drafts_store.reset()
        prompt_store.reset()
        media_store.reset()
        docs.close()
        prompts.close()
        items.close()


def _write(
    corpus,
    body="Export your data.",
    *,
    slug="export",
    locale="en-GB",
    source=None,
    review=True,
    flow=None,
    cited=None,
    **update,
):
    docs = drafts_store.connection()
    run = docs_store.create_run(
        docs,
        prompt="Write about exports",
        guideline_set=PROFILE,
        document_type=TEMPLATE,
        created_by=None,
    )
    doc_runs._record_profile(
        docs, run, documentation_profiles.capture(), PROFILE, TEMPLATE
    )
    citations = cited or {corpus.requested: REQUESTED}
    doc_id = docs_store.upsert_document(
        docs,
        slug=slug,
        title=slug.title(),
        guideline_set=PROFILE,
        document_type=TEMPLATE,
        body=body,
        statement_ids=list(citations),
        cited_statements=citations,
        review={
            "exposure": {"status": "pass" if review else "unchecked"},
            "conformance": {"status": "pass"},
            "attempts": 1,
            "passed": True,
        },
        run_id=run,
        locale=locale,
        source_document_id=source,
        source_revision=1 if source else None,
        flows=[flow.model_dump(mode="json")] if flow else [],
        **update,
    )
    docs_store.finish_run(docs, run, outcome="document_written", document_id=doc_id)
    return doc_id


def _image(*, locale="en", labelled=True):
    item = media.create(
        media_samples.png(),
        media.Details(alt_text="The export button", locale=locale),
        origin="uploaded",
        actor="writer",
    )
    if labelled:
        media.set_label(item.id, [EXTERNAL.id], curator="writer")
    return item.id


def _render():
    return site.render_public(PROFILE, title="Example & Help")


def test_only_reviewed_pages_and_hashed_assets_ship(library):
    item = _image()
    body = f"Get your workspace export.\n\n![Export button](media:{item})"
    article = _write(library, body)
    _write(library, body, slug="another")
    files = _render()
    png = media_samples.png()
    path = f"media/{hashlib.sha256(png).hexdigest()}.png"
    assert set(files) == {
        "index.html",
        "how-to/export.html",
        "how-to/another.html",
        "site.css",
        "site.js",
        "search-index.js",
        path,
    }
    assert files[path] == png
    assert b"Example &amp; Help" in files["index.html"]
    assert f'<img src="../{path}"'.encode() in files["how-to/export.html"]
    assert b"Get your" in files["search-index.js"]
    public = b"".join(files.values())
    for internal in (
        article,
        item,
        library.requested,
        REQUESTED,
        "site-report.html",
        "images-wanted.html",
        "concept/",
        "/api/media/",
        "Maintenance:",
    ):
        assert internal.encode() not in public
    assert _render() == files


def test_a_profile_requires_pages_written_for_its_external_audience(library):
    with pytest.raises(site.SiteRefused, match="no pages"):
        _render()
    _audience(INTERNAL)
    _write(library)
    with pytest.raises(site.SiteRefused, match="requires an external audience"):
        _render()
    _audience(EXTERNAL)
    with pytest.raises(
        site.SiteRefused, match="not written for this external audience"
    ):
        _render()


def test_a_single_unreviewed_article_blocks_the_release(library):
    _write(library)
    _write(library, slug="unchecked", review=False)
    with pytest.raises(site.SiteRefused, match="exposure and conformance"):
        _render()


def test_stale_translation_is_refused(library):
    original = _write(library)
    _write(
        library,
        "Exporteer je gegevens.",
        slug="exporteer",
        locale="nl-NL",
        source=original,
    )
    assert b'lang="nl-NL"' in _render()["how-to/exporteer.html"]
    _write(library)
    with pytest.raises(site.SiteRefused, match="translation is out of date"):
        _render()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("hidden", "may not see"),
        ("wrong-locale", "locale"),
        ("replaced", "confirm the audience label"),
        ("deleted", "no longer exists"),
        ("missing", "missing"),
        ("corrupt", "digest"),
    ],
)
def test_ineligible_media_blocks_the_release(library, case, reason):
    item = _image(
        locale="nl" if case == "wrong-locale" else "en", labelled=case != "hidden"
    )
    _write(library, f"![Export button](media:{item})")
    key = media_store.key(media.find(item))
    if case == "replaced":
        media.replace_content(item, media_samples.png(colour=1), actor="writer")
    if case == "deleted":
        media.delete(item)
    if case == "missing":
        media_store.blobs().remove(key)
    if case == "corrupt":
        media_store.blobs().put(key, media_samples.png(colour=1))
    with pytest.raises(site.SiteRefused, match=reason):
        _render()


def test_hidden_statements_block_the_whole_release(library):
    _write(library)
    _write(library, slug="hidden", cited={library.failed: "Private."})
    with pytest.raises(site.SiteRefused, match="can no longer see"):
        _render()


def test_a_hidden_flow_step_blocks_the_release(library, db):  # noqa: F811
    drawing = flows.draw_flow(reads.StoreFlowReader(db), library.requested)
    assert drawing is not None
    flow = StoredFlow(
        name="export", title="Export", start=library.requested, drawing=drawing
    )
    _write(library, "```flow\nexport\n```", flow=flow)
    with pytest.raises(site.SiteRefused, match="flow export"):
        _render()


def test_a_changed_statement_requires_a_revision(library):
    _write(library, cited={library.requested: "Previous wording."})
    with pytest.raises(site.SiteRefused, match="revise the document"):
        _render()


def test_internal_ids_in_prose_or_code_are_refused(library):
    _write(library, f"Example: `{library.requested}`.")
    with pytest.raises(site.SiteRefused, match="internal IDs"):
        _render()


def test_package_checks_only_its_exact_selection(library):
    article = _write(library)
    _write(library, slug="unrelated", review=False)
    site.validate_documents(PROFILE, {article: (1, "en-GB")})
    for key, pin in [
        (article, (2, "en-GB")),
        (article, (1, "nl-NL")),
        ("missing", (1, "en-GB")),
    ]:
        with pytest.raises(site.SiteRefused, match="profile, revision and locale"):
            site.validate_documents(PROFILE, {key: pin})


def test_package_requires_every_placed_media_pin_without_fetching_it_twice(
    library, monkeypatch
):
    item = _image()
    article = _write(library, f"![Export button](media:{item})")
    pins = {article: (1, "en-GB")}
    monkeypatch.setattr(
        media, "stored_bytes", lambda *_: pytest.fail("unexpected download")
    )
    with pytest.raises(site.SiteRefused, match="locale-specific pin"):
        site.validate_documents(PROFILE, pins, media_pins={(item, "nl-NL")})
    site.validate_documents(PROFILE, pins, media_pins={(item, "en-GB")})


def test_shared_recording_is_fetched_once_and_linked_from_both_pages(
    library, monkeypatch
):
    video = b"\x00\x00\x00\x10ftypisom\x00\x00\x02\x00"
    item = media.create(
        video,
        media.Details(alt_text="Steps", locale="neutral"),
        origin="uploaded",
        actor="writer",
    )
    media.set_label(item.id, [EXTERNAL.id], curator="writer")
    body = f"![Steps](media:{item.id})"
    _write(library, body)
    _write(library, body, slug="another")
    calls = []

    def fetch(row):
        calls.append(row["id"])
        return video

    monkeypatch.setattr(media, "stored_bytes", fetch)
    files = _render()
    assert calls == [item.id]
    path = f"media/{hashlib.sha256(video).hexdigest()}.mp4"
    assert files[path] == video
    for slug in ("export", "another"):
        assert f'<video src="../{path}"'.encode() in files[f"how-to/{slug}.html"]


def test_reject_oversized_recording_before_fetching_it(library, monkeypatch):
    item = _image()
    _write(library, f"![Export button](media:{item})")
    media_store.connection().execute(
        "UPDATE media_items SET byte_size = ?", (site.MAX_RELEASE + 1,)
    )
    monkeypatch.setattr(
        media, "stored_bytes", lambda *_: pytest.fail("unexpected download")
    )
    with pytest.raises(site.SiteRefused, match="256 MiB"):
        _render()
