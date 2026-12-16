"""Media: what is accepted, what is served, and to whom."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response

import media_samples
from mycelium import (
    audiences,
    auth,
    auth_store,
    drafts_store,
    media,
    media_formats,
    media_store,
    runtime,
    server,
    store,
)
from mycelium.http.media import UNSATISFIABLE, byte_range
from mycelium.media_bytes import BlobKey

# --- formats ----------------------------------------------------------------


def test_a_png_loses_its_text_chunks_and_keeps_its_picture():
    original = media_samples.png(text=b"GPS\x0052.1,4.3")

    cleaned = media_formats.clean(original)

    assert cleaned.content_type == "image/png"
    assert b"tEXt" not in cleaned.data
    assert cleaned.data == media_samples.png()


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def test_a_jpeg_loses_exif_and_comments_but_keeps_jfif():
    jfif = _jpeg_segment(0xE0, b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00")
    exif = _jpeg_segment(0xE1, b"Exif\x00\x00GPSINFO")
    comment = _jpeg_segment(0xFE, b"shot on a phone")
    scan = _jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x12\x34\xff\xd9"
    original = b"\xff\xd8" + jfif + exif + comment + scan

    cleaned = media_formats.clean(original)

    assert cleaned.data == b"\xff\xd8" + jfif + scan


def test_a_gif_keeps_only_frames_timing_and_looping():
    header = b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0, 0, 0)
    comment = b"\x21\xfe\x05hello\x00"
    looping = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    timing = b"\x21\xf9\x04\x00\x0a\x00\x00\x00"
    frame = b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\x00"

    cleaned = media_formats.clean(header + comment + looping + timing + frame + b";")

    assert cleaned.data == header + looping + timing + frame + b";"


def test_an_mp4_metadata_box_becomes_free_space_of_the_same_size():
    ftyp = struct.pack(">I", 16) + b"ftypisom" + b"\x00\x00\x02\x00"
    udta = struct.pack(">I", 16) + b"udta" + b"location"
    moov = struct.pack(">I", 8 + len(udta)) + b"moov" + udta
    original = ftyp + moov

    cleaned = media_formats.clean(original)

    assert len(cleaned.data) == len(original)
    assert b"udta" not in cleaned.data and b"location" not in cleaned.data
    assert cleaned.data.endswith(struct.pack(">I", 16) + b"free" + bytes(8))


@pytest.mark.parametrize(
    "data",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        b"<!DOCTYPE html><html><script>alert(1)</script></html>",
        b"%PDF-1.7\n",
        media_samples.png()[:30],
    ],
    ids=["svg", "html", "pdf", "truncated-png"],
)
def test_anything_else_is_refused(data):
    with pytest.raises(media_formats.Rejected):
        media_formats.clean(data)


# --- through the running app, auth on ------------------------------------------


@contextmanager
def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", "on")
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "test-secret")
    store.reset_substrate()
    auth_store.reset()
    drafts_store.reset()
    runtime.ctx = None
    from mycelium import embed

    monkeypatch.setattr(embed, "embed", lambda text: [1.0] + [0.0] * 767)
    from mycelium.http import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def client(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as test_client:
        yield test_client


def _bearer(role: str) -> dict[str, str]:
    conn = runtime.auth_db()
    with store.transaction(conn):
        user = auth.create_user(conn, name=role, role=role, type="service")
        raw, _ = auth.issue_token(conn, user_id=user, name="t", scope=role)
    return {"Authorization": f"Bearer {raw}"}


def _statement(client: TestClient, headers: dict[str, str], text: str) -> str:
    r = client.post(
        "/upsert-statement",
        headers=headers,
        json={
            "kind": "state",
            "text": text,
            "links": [],
            "allow_phrasing_violations": True,
        },
    )
    assert r.status_code == 200, r.text
    return str(r.json()["statement_id"])


def _upload(
    client: TestClient, headers: dict[str, str], statement_id: str, data: bytes
) -> dict[str, object]:
    r = client.post(
        "/api/media",
        headers=headers,
        params={"alt_text": "The export dialog", "statement_id": statement_id},
        content=data,
    )
    assert r.status_code == 200, r.text
    body: dict[str, object] = r.json()
    return body


def test_an_upload_is_served_stripped_and_sandboxed(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")

    item = _upload(client, admin, statement, media_samples.png(text=b"author\x00me"))
    r = client.get(str(item["url"]), headers=admin)

    assert r.status_code == 200
    assert r.content == media_samples.png()
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["content-disposition"].startswith("inline; filename=")
    again = client.get(
        str(item["url"]), headers={**admin, "If-None-Match": r.headers["etag"]}
    )
    assert again.status_code == 304


def test_an_upload_over_the_cap_is_refused_before_it_is_read(client, monkeypatch):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    monkeypatch.setattr(media, "max_bytes", lambda: 64)

    r = client.post(
        "/api/media",
        headers=admin,
        params={"alt_text": "x", "statement_id": statement},
        content=media_samples.png() + bytes(100),
    )

    assert r.status_code == 413
    assert media.library() == []


def test_an_svg_upload_is_refused(client):
    admin = _bearer("admin")
    r = client.post(
        "/api/media", headers=admin, params={"alt_text": "x"}, content=b"<svg/>"
    )
    assert r.status_code == 415


def _visible_to(item: dict[str, object], audience_id: str) -> bool:
    row = media_store.get(media._conn(), str(item["id"]))
    assert row is not None
    return media.visible_to(row, audiences.resolve(audience_id, audiences.live()))


def test_a_reader_gets_media_whatever_its_audience_label(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    item = _upload(client, admin, statement, media_samples.png())
    reader = _bearer("reader")

    assert client.get(str(item["url"]), headers=reader).status_code == 200
    listed = client.post(
        "/list-media", headers=reader, json={"statement_id": statement}
    )
    assert [entry["id"] for entry in listed.json()] == [item["id"]]
    assert not _visible_to(item, "external-technical")
    r = client.put(
        f"/api/media/{item['id']}/audiences",
        headers=admin,
        json={"audiences": ["external-technical"]},
    )
    assert r.status_code == 200, r.text
    assert _visible_to(item, "external-technical")


def test_an_upload_link_takes_one_file_without_sign_in(client):
    writer = _bearer("writer")
    r = client.post(
        "/create-media-upload", headers=writer, json={"alt_text": "The invoice list"}
    )
    assert r.status_code == 200, r.text
    url = r.json()["upload_url"]

    assert client.post(url, content=b"<svg/>").status_code == 415
    done = client.post(url, content=media_samples.png())
    assert done.status_code == 201, done.text
    assert client.post(url, content=media_samples.png()).status_code == 404

    item = media.get(done.json()["media_id"])
    assert (item.origin, item.audiences, item.attachments) == ("agent", None, [])


def test_applying_a_draft_attaches_its_media_evidence(client):
    admin = _bearer("admin")
    item = media.create(
        media_samples.png(),
        media.Details(alt_text="The SSO settings page"),
        origin="agent",
        actor="d1",
    )
    drafter = auth.Principal(id="d1", name="D", role="drafter", type="service")
    token = auth.current_principal.set(drafter)
    session = auth.current_session_id.set("sess-media")
    try:
        queued = server.upsert_statement(
            "capability",
            "An admin can enforce SSO for a workspace.",
            [],
            allow_phrasing_violations=True,
        )
        server.set_operation_evidence(
            queued["draft_id"],
            queued["operation_ref"],
            [{"kind": "media", "media_id": item.id, "claim": "The toggle exists."}],
            queued["revision"],
        )
        draft = server.get_draft(queued["draft_id"])
        server.submit_draft(queued["draft_id"])
    finally:
        auth.current_session_id.reset(session)
        auth.current_principal.reset(token)

    assert (
        draft["ops"][0]["evidence"][0]["excerpt"] == "Alt text: The SSO settings page"
    )
    r = client.post(f"/api/drafts/{queued['draft_id']}/approve", headers=admin)
    assert r.status_code == 200, r.text
    statement_id = r.json()["results"][0]["result"]["statement_id"]
    assert [(a.kind, a.id) for a in media.get(item.id).attachments] == [
        ("statement", statement_id)
    ]


def test_merging_a_statement_moves_its_media(client):
    admin = _bearer("admin")
    kept = _statement(client, admin, "A workspace export downloads as CSV.")
    gone = _statement(client, admin, "Workspace exports download as CSV files.")
    item = _upload(client, admin, gone, media_samples.png())

    r = client.post(
        "/merge-statements", headers=admin, json={"from_id": gone, "into_id": kept}
    )

    assert r.status_code == 200, r.text
    assert [(a.kind, a.id) for a in media.get(str(item["id"])).attachments] == [
        ("statement", kept)
    ]


def test_media_is_old_by_age_or_by_product_version():
    from datetime import UTC, datetime

    from mycelium import product_settings

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    def row(captured_at: str, version: str | None) -> sqlite3.Row:
        found: sqlite3.Row = conn.execute(
            "SELECT ? AS captured_at, ? AS content_updated_at, ? AS product_version",
            (captured_at, captured_at, version),
        ).fetchone()
        return found

    config = product_settings.MediaSettings(stale_after_days=30, product_version="2.0")
    now = datetime(2026, 6, 1, tzinfo=UTC)

    assert media.stale_reasons(row("2026-05-20", "2.0"), config, now) == []
    assert media.stale_reasons(row("2026-01-01", "1.4"), config, now) == [
        "older than 30 days",
        "captured against 1.4; the product is at 2.0",
    ]


def test_media_reaches_the_audiences_that_include_its_label(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A project archive can be restored.")
    r = client.put(
        f"/api/statements/{statement}/audiences",
        headers=admin,
        json={"audiences": ["external-non-technical"], "reason": "public"},
    )
    assert r.status_code == 200, r.text
    general, technical = (
        _upload(client, admin, statement, media_samples.png()) for _ in range(2)
    )
    for item, audience in (
        (general, "external-non-technical"),
        (technical, "external-technical"),
    ):
        r = client.put(
            f"/api/media/{item['id']}/audiences",
            headers=admin,
            json={"audiences": [audience]},
        )
        assert r.status_code == 200, r.text

    def served(audience: str) -> list[bool]:
        return [_visible_to(item, audience) for item in (general, technical)]

    # External technical includes external non-technical, not the reverse.
    assert served("external-technical") == [True, True]
    assert served("external-non-technical") == [True, False]


def test_a_curator_agent_replaces_and_an_admin_deletes_media(client):
    writer, drafter, admin = _bearer("writer"), _bearer("drafter"), _bearer("admin")
    statement = _statement(client, writer, "Invoices can be exported as CSV.")
    item = _upload(client, writer, statement, media_samples.png())

    def edit(headers: dict[str, str], **request: object) -> Response:
        return client.post(
            "/edit-media",
            headers=headers,
            json={"request": {"media_id": item["id"], **request}},
        )

    assert edit(drafter, action="confirm_label").status_code == 403
    link = edit(writer, action="replace_content")
    assert link.status_code == 200, link.text
    done = client.post(link.json()["upload_url"], content=media_samples.png())
    assert done.json()["media_id"] == item["id"]
    assert media.get(str(item["id"])).content_version == 2
    assert edit(writer, action="delete").status_code == 403
    assert edit(admin, action="delete").json() == {"deleted": True}
    listed = client.post("/list-media", headers=writer, json={"show": "all"})
    assert listed.json() == []


# --- ranges --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("bytes=0-99", (0, 100)),
        ("bytes=500-", (500, 500)),
        ("bytes=-200", (800, 200)),
        ("bytes=-5000", (0, 1000)),
        ("bytes=900-5000", (900, 100)),
        ("bytes=1000-", UNSATISFIABLE),
        ("bytes=-0", UNSATISFIABLE),
        ("bytes=0-9,20-29", None),
        ("bytes=9-0", None),
        ("items=0-9", None),
        ("bytes=a-b", None),
        ("bytes=", None),
        (f"bytes={'9' * 5000}-", UNSATISFIABLE),
        (f"bytes=0-{'9' * 5000}", (0, 1000)),
    ],
)
def test_a_range_header_names_at_most_one_part_of_the_content(header, expected):
    assert byte_range(header, 1000) == expected


def test_a_recording_is_served_in_the_range_asked_for(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    item = _upload(client, admin, statement, media_samples.png())
    url, whole = str(item["url"]), media_samples.png()

    def get(**headers: str) -> Response:
        return client.get(url, headers={**admin, **headers})

    part = get(Range="bytes=10-19")
    assert part.status_code == 206
    assert part.content == whole[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{len(whole)}"
    assert part.headers["accept-ranges"] == "bytes"
    assert part.headers["x-content-type-options"] == "nosniff"

    past = get(Range=f"bytes={len(whole)}-")
    assert past.status_code == 416
    assert past.headers["content-range"] == f"bytes */{len(whole)}"

    assert get(Range="bytes=0-1,4-5").content == whole
    stale = get(**{"Range": "bytes=10-19", "If-Range": '"an-older-version"'})
    assert (stale.status_code, stale.content) == (200, whole)


def test_content_replaced_while_it_is_being_read_is_still_served(client, monkeypatch):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    item = _upload(client, admin, statement, media_samples.png())
    newer = media_samples.png(colour=1)
    find, replaced = media.find, False

    def find_then_replace(media_id: str) -> sqlite3.Row:
        nonlocal replaced
        row = find(media_id)
        if not replaced:
            replaced = True
            media.replace_content(media_id, newer, actor="admin")
        return row

    monkeypatch.setattr(media, "find", find_then_replace)

    served = client.get(str(item["url"]), headers=admin)

    assert (served.status_code, served.content) == (200, newer)


# --- the byte store --------------------------------------------------------------


def _held(item_id: object) -> list[str]:
    folder = Path(os.environ["MYCELIUM_DATA_DIR"]) / "media" / str(item_id)
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def test_replacing_and_deleting_remove_the_bytes_they_supersede(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    item = _upload(client, admin, statement, media_samples.png())
    first = hashlib.sha256(media_samples.png()).hexdigest()
    second = hashlib.sha256(media_samples.png(colour=9)).hexdigest()
    assert _held(item["id"]) == [first]

    r = client.put(
        f"/api/media/{item['id']}/content",
        headers=admin,
        content=media_samples.png(colour=9),
    )

    assert r.status_code == 200, r.text
    assert _held(item["id"]) == [second]
    assert client.get(str(item["url"]), headers=admin).content == media_samples.png(
        colour=9
    )

    assert client.delete(f"/api/media/{item['id']}", headers=admin).status_code == 200
    assert _held(item["id"]) == []


def test_an_item_that_is_refused_leaves_no_bytes_behind(client):
    def refuse(conn: sqlite3.Connection) -> None:
        raise LookupError("refused")

    with pytest.raises(LookupError):
        media.create(
            media_samples.png(),
            media.Details(alt_text="The export dialog"),
            origin="agent",
            actor=None,
            claim=refuse,
        )

    assert media.library() == []
    assert not list(Path(os.environ["MYCELIUM_DATA_DIR"]).glob("media/*/*"))


def test_a_refused_replacement_keeps_the_content_there_was(client):
    item = media.create(
        media_samples.png(),
        media.Details(alt_text="The export dialog"),
        origin="agent",
        actor=None,
    )

    def refuse(conn: sqlite3.Connection) -> None:
        raise LookupError("refused")

    with pytest.raises(LookupError):
        media.replace_content(
            item.id, media_samples.png(colour=9), actor=None, claim=refuse
        )

    assert _held(item.id) == [hashlib.sha256(media_samples.png()).hexdigest()]
    assert media.get(item.id).content_version == 1


def test_media_an_earlier_build_stored_is_served_after_the_upgrade(
    tmp_path, monkeypatch
):
    data = media_samples.png()
    key = BlobKey("med_000000000001", hashlib.sha256(data).hexdigest())
    at = "2026-08-01T00:00:00.000Z"
    with closing(store.connect(tmp_path / "mycelium.db")) as substrate:
        store.migrate(substrate)
    with closing(media_store.connect(tmp_path / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        conn.execute(
            "INSERT INTO media_items (id, content_type, byte_size, sha256, "
            "content_updated_at, alt_text, origin, created_at, updated_at) "
            "VALUES (?, 'image/png', ?, ?, ?, 'The export dialog', 'uploaded', ?, ?)",
            (key.media_id, len(data), key.sha256, at, at, at),
        )
        media_samples.legacy_bytes_table(conn, {key.media_id: data})

    with _app(tmp_path, monkeypatch) as test_client:
        r = test_client.get(media.content_url(key.media_id), headers=_bearer("reader"))

        assert (r.status_code, r.content) == (200, data)
        assert _held(key.media_id) == [key.sha256]


def test_an_instance_does_not_start_on_another_byte_store(tmp_path, monkeypatch):
    from mycelium import media_bytes

    with closing(store.connect(tmp_path / "mycelium.db")) as substrate:
        store.migrate(substrate)
    with closing(media_store.connect(tmp_path / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        media_store.check_store(conn, media_bytes.MemoryBlobs(), record=True)

    with pytest.raises(media_store.StoreMismatch):
        server.init(tmp_path)


def test_media_variants_share_attachments_but_keep_their_own_audiences(client):
    admin = _bearer("admin")
    statement = _statement(client, admin, "A workspace export downloads as CSV.")
    original = _upload(client, admin, statement, media_samples.png())
    root = str(original["id"])

    def variant(locale: str, alt: str) -> str:
        response = client.post(
            "/api/media",
            headers=admin,
            params={"variant_of": root, "locale": locale, "alt_text": alt},
            content=media_samples.png(colour=1),
        )
        assert response.status_code == 200, response.text
        assert response.json()["attachments"] == original["attachments"]
        return str(response.json()["id"])

    assert media.offers([statement], [], None, "nl") == [
        media.MissingVariant(description="The export dialog", locale="nl")
    ]
    nl = variant("nl", "Uitvoer")
    regional = variant("nl-nl", "Exporteren")
    neutral = variant("neutral", "Export icon")
    assert media.get(regional).locale == "nl-NL"
    assert media.get(root).other_locales == ["neutral", "nl", "nl-NL"]
    assert media.library("unattached") == []

    def selected(locale: str | None, audience: audiences.Audience | None = None) -> str:
        [offer] = media.offers([statement], [], audience, locale)
        assert isinstance(offer, media.Offer)
        return offer.id

    assert selected(None) == root
    assert selected("nl-NL") == regional
    assert selected("nl-BE") == nl
    assert selected("fr") == neutral
    external = audiences.resolve("external-technical", audiences.live())
    assert external
    assert media.offers([statement], [], external, "nl-NL") == []
    media.set_label(nl, [external.id], curator="curator")
    assert selected("nl-NL", external) == nl
    assert set(media.placeable([root, nl, regional, neutral], external, "nl-NL")) == {
        nl
    }
    assert media.placeable([nl], external, "de") == {}

    media.detach(regional, "statement", statement)
    assert media.for_target("statement", statement) == []
    media.attach(nl, "statement", statement, actor="writer")
    media.delete(root)
    assert {item.id for item in media.for_target("statement", statement)} == {
        nl,
        regional,
        neutral,
    }
    assert selected("nl-NL") == regional


def test_variant_upload_link_and_publication_check_the_locale(client):
    writer = _bearer("writer")
    statement = _statement(client, writer, "Invoices can be exported as CSV.")
    source = _upload(client, writer, statement, media_samples.png())
    request = {"alt_text": "Facturen", "locale": "nl", "variant_of": source["id"]}
    assert (
        client.post(
            "/create-media-upload", headers=_bearer("drafter"), json=request
        ).status_code
        == 403
    )
    link = client.post("/create-media-upload", headers=writer, json=request)
    assert link.status_code == 200, link.text
    data = media_samples.png(colour=2)
    done = client.post(link.json()["upload_url"], content=data)
    item = media.get(done.json()["media_id"])
    assert item.variant_of == source["id"] and item.locale == "nl"
    body = f"![Facturen](media:{item.id})"
    assert media.published_files(body, None, "nl-NL")[0][1] == data
    with pytest.raises(ValueError, match="locale de"):
        media.published_files(body, None, "de")
    with pytest.raises(ValueError, match="already has"):
        media.update(
            str(source["id"]),
            media.Details(alt_text="Facturen", locale="NL"),
            actor="writer",
        )
    with pytest.raises(ValueError, match="language tag"):
        media.Details(alt_text="Facturen", locale="nl/BE")
