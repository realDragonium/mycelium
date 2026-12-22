"""Which documents a website shows, and where, comes from Mycelium."""

import hashlib
import json

import pytest

import media_samples
from docgen_corpus import db  # noqa: F401
from mycelium import docs_store, drafts_store, errors, media, server, website_pages
from mycelium.docgen import astro_worker, site_publishers, site_source
from test_public_site import PROFILE, _image, _write, library  # noqa: F401
from test_site_builds import (  # noqa: F401
    BUILD,
    SELECTION,
    _astro,
    _finish,
    _review,
    reset_worker,
)
from test_site_deployments import _save, client  # noqa: F401

DESCRIPTION = "How do I export my data?"


def _place(document, path="data/export", description=DESCRIPTION, position=None, at=0):
    return server.set_website_page(document, path, description, position, at)


def _read(document):
    row = server.get_generated_document(document)
    return row["website_page"], row["website_page_version"]


def test_pages_move_with_their_translations_and_resist_stale_edits(library):  # noqa: F811
    english = _write(library)
    dutch = _write(library, slug="exporteren", locale="nl-NL", source=english)
    assert _read(english) == (None, 0)
    saved = _place(english, position=2)
    assert _place(english, position=2) == saved
    _place(dutch, description="Hoe exporteer ik?", position=2)
    with pytest.raises(errors.Conflict):
        _place(english, "data/other")
    _place(english, "data/download", position=1, at=1)
    assert _read(dutch) == (
        {"path": "data/download", "description": "Hoe exporteer ik?", "position": 1},
        2,
    )
    server.set_website_page(dutch, None, None, None, 2)
    assert _read(dutch) == (None, 3)
    assert _read(english)[0]["path"] == "data/download"
    (summary, _) = sorted(
        server.list_generated_documents()["documents"], key=lambda d: d["id"] != english
    )
    assert summary["website_page"] == _read(english)[0]


def test_one_address_belongs_to_one_article(library):  # noqa: F811
    _place(_write(library))
    other = _write(library, slug="other", locale="nl-NL")
    with pytest.raises(ValueError, match="already uses"):
        _place(other)


@pytest.mark.parametrize(
    "path", ["/data", "data/", "Data", "data//x", "../x", "a b", "", "a" * 201]
)
def test_unsafe_paths_are_refused(library, path):  # noqa: F811
    with pytest.raises(ValueError, match="page path"):
        _place(_write(library), path)


@pytest.mark.parametrize("text", ["", " padded", "two\nlines", "x" * 301, None])
def test_descriptions_are_one_short_line(library, text):  # noqa: F811
    with pytest.raises(ValueError, match="description"):
        _place(_write(library), description=text)


def test_a_revision_keeps_the_page(library):  # noqa: F811
    document = _write(library)
    _place(document)
    conn = drafts_store.connection()
    docs_store.upsert_document(
        conn,
        slug="export",
        title="Export",
        body="Newer",
        guideline_set=PROFILE,
        document_type="how-to",
        updates=document,
        replacing=docs_store.body_digest("Export your data."),
        expected_revision=1,
        locale="en-GB",
    )
    assert _read(document)[0]["path"] == "data/export"
    website_pages.validate_archive(conn)
    conn.execute("UPDATE generated_documents SET page_version = 0")
    with pytest.raises(ValueError, match="version"):
        website_pages.validate_archive(conn)


def test_http_requires_a_version(client, library):  # noqa: F811
    route = f"/api/documentation/documents/{_write(library)}/website-page"
    body = {"path": "data/export", "description": DESCRIPTION}
    assert client.put(route, json=body).status_code == 422
    saved = client.put(route, json=body | {"expected_version": 0})
    assert saved.json()["website_page"]["path"] == "data/export"
    moved = body | {"path": "data/x", "expected_version": 0}
    assert client.put(route, json=moved).status_code == 409


@pytest.fixture
def template(monkeypatch):
    """A website project that holds only its design."""
    builds, uploads = [], []

    def checkout(repository, ref, root):
        (root / "src").mkdir()
        (root / "src/site.ts").write_text("")
        return "e" * 40

    def build(root, url, progress):
        documents = json.loads((root / ".mycelium/documents.json").read_text())
        builds.append(documents)
        (root / "dist/files").mkdir(parents=True)
        for asset in (root / "src/assets").iterdir():
            (root / "dist/files" / asset.name).write_bytes(asset.read_bytes())
        (root / "dist/index.html").write_text(
            "".join(d["title"] for d in documents.values())
        )

    monkeypatch.setattr(site_source, "checkout", checkout)
    monkeypatch.setattr(astro_worker, "build", build)
    monkeypatch.setattr(
        site_publishers, "publish", lambda target, files, **kw: uploads.append(files)
    )
    return builds, uploads


def test_a_design_only_project_gets_every_placed_document(client, library, template):  # noqa: F811
    builds, uploads = template
    asset = _image()
    media.update(
        asset,
        media.Details(
            alt_text="The export button", locale="en", caption="The export screen"
        ),
        actor="writer",
    )
    body = f"Export.\n\n![Export](media:{asset})"
    placed = _write(library, body)
    _write(library, slug="draft-guide")
    _save(_astro())
    empty = _finish(client, client.post(BUILD, json=SELECTION).json()["id"])
    assert "No document has a website page yet" in empty["error"]

    _place(placed, position=3)
    key, plan = _review(client)
    assert plan["unplaced"] == ["Draft-Guide"]
    digest = hashlib.sha256(media_samples.png()).hexdigest()
    name = f"guide-{digest[:16]}.png"
    assert builds == [
        {
            placed: {
                "title": "Export",
                "body": body,
                "locale": "en-GB",
                "revision": 1,
                "document_type": "how-to",
                "path": "data/export",
                "description": DESCRIPTION,
                "position": 3,
                "media": {asset: {"asset": name, "caption": "The export screen"}},
            }
        }
    ]
    params = SELECTION | {"build_id": key, "digest": plan["digest"]}
    result = client.post("/api/documentation/deployments/publish", params=params)
    assert result.status_code == 200, result.text
    assert uploads[0][f"files/{name}"] == media_samples.png()


def test_an_unreviewed_document_stops_the_build(client, library, template):  # noqa: F811
    _place(_write(library, review=False))
    _save(_astro())
    result = _finish(client, client.post(BUILD, json=SELECTION).json()["id"])
    assert "Cannot publish 'Export'" in result["error"]
    assert not template[0]


def test_an_approval_lost_after_review_blocks_publishing(client, library, template):  # noqa: F811
    asset = _image()
    _place(_write(library, f"![Export](media:{asset})"))
    _save(_astro())
    key, plan = _review(client)
    media.set_label(asset, [], curator="writer")
    params = SELECTION | {"build_id": key, "digest": plan["digest"]}
    result = client.post("/api/documentation/deployments/publish", params=params)
    assert result.status_code == 400
    assert not template[1]


def test_a_newer_revision_after_review_blocks_publishing(client, library, template):  # noqa: F811
    document = _write(library)
    _place(document)
    _save(_astro())
    key, plan = _review(client)
    conn = drafts_store.connection()
    with conn:
        conn.execute(
            "UPDATE generated_documents SET current_revision = 2 WHERE id = ?",
            (document,),
        )
    params = SELECTION | {"build_id": key, "digest": plan["digest"]}
    result = client.post("/api/documentation/deployments/publish", params=params)
    assert result.status_code == 400
    assert not template[1]


@pytest.mark.parametrize("change", ["remove", "move", "describe", "caption"])
def test_a_changed_page_after_review_blocks_publishing(
    client,  # noqa: F811
    library,  # noqa: F811
    template,
    change,
):
    asset = _image()
    document = _write(library, f"![Export](media:{asset})")
    _place(document)
    _save(_astro())
    key, plan = _review(client)
    if change == "remove":
        _place(document, None, None, at=1)
    elif change == "move":
        _place(document, "data/download", at=1)
    elif change == "describe":
        _place(document, description="Something else", at=1)
    else:
        details = media.Details(alt_text="Export", locale="en", caption="New")
        media.update(asset, details, actor="writer")
    params = SELECTION | {"build_id": key, "digest": plan["digest"]}
    result = client.post("/api/documentation/deployments/publish", params=params)
    assert result.status_code in (400, 409)
    assert not template[1]


def test_a_page_added_after_review_waits_for_the_next_build(client, library, template):  # noqa: F811
    _place(_write(library))
    _save(_astro())
    key, plan = _review(client)
    _place(_write(library, slug="draft-guide"), "data/draft")
    params = SELECTION | {"build_id": key, "digest": plan["digest"]}
    result = client.post("/api/documentation/deployments/publish", params=params)
    assert result.status_code == 200, result.text
