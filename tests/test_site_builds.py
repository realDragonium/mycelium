"""Integrated site builds with real document and media policy and fake I/O."""

import hashlib
import io
import json
import threading
import time
import zipfile

import pytest

import media_samples
from docgen_corpus import db  # noqa: F401
from mycelium import auth, errors, media, site_settings
from mycelium.docgen import (
    astro_worker,
    site_builds,
    site_package,
    site_preview,
    site_publishers,
    site_source,
    site_uploads,
)
from mycelium.http.authentication import AuthMiddleware
from mycelium.http.site_deployments import BASE
from test_public_site import _image, _write, library  # noqa: F401
from test_site_deployments import _destination, _save, client  # noqa: F401

COMMIT = "e" * 40
SELECTION = {"name": "Live", "revision": 1}
BUILD = BASE + "/build"


def _astro(**overrides):
    fields = dict(
        name="Live",
        website="Help",
        renderer="astro",
        title="",
        repository="org/help",
        ref="main",
        site_module="src/site.ts",
    )
    return _destination(**(fields | overrides))


@pytest.fixture(autouse=True)
def reset_worker(monkeypatch):
    monkeypatch.setenv("MYCELIUM_ASTRO_IMAGE", "astro:test")
    monkeypatch.setattr(site_builds, "_current", None)
    monkeypatch.setattr(site_builds, "_expiry", None)
    monkeypatch.setattr(site_uploads, "_uploads", {})
    yield
    site_uploads.drain()
    if site_builds._expiry:
        site_builds._expiry.cancel()


@pytest.fixture
def project(client, library, monkeypatch, request):  # noqa: F811
    asset = _image()
    body = f"![Export](media:{asset})"
    if getattr(request, "param", None) == "template":
        body = "Export your data."
    document = _write(library, body)
    pin = dict(
        id=asset,
        asset="export.png",
        version=1,
        sha256=hashlib.sha256(media_samples.png()).hexdigest(),
    )
    article = {"id": document, "revision": 1, "media": [pin]}
    runs, uploads = [], []

    def checkout(repository, ref, root):
        assert (repository, ref) == ("org/help", "main")
        (root / "sources").mkdir()
        (root / "sources/article.json").write_text(
            json.dumps({"documents": {"en-GB": article}})
        )
        (root / "src").mkdir()
        (root / "src/site.ts").write_text(
            "export const site = 'https://other.invalid';"
        )
        return COMMIT

    def build(root, url, progress):
        runs.append((root, url))
        assert (root / "src/site.ts").read_text() == f'export const site = "{url}";\n'
        reviewed = json.loads((root / ".mycelium/documents.json").read_text())
        assert reviewed == {
            document: dict(
                title="Export",
                body=body,
                locale="en-GB",
                revision=1,
                document_type="how-to",
            )
        }
        dist = root / "dist"
        (dist / "_astro").mkdir(parents=True)
        (dist / "_astro/export.hash.png").write_bytes(
            (root / "src/assets/export.png").read_bytes()
        )
        (dist / "_astro/theme.css").write_text("main{color:green}")
        (dist / "index.html").write_text(
            '<link rel="stylesheet" href="/_astro/theme.css"><script>evil()</script>'
            f'<main>{url}<img src="/_astro/export.hash.png" onload="evil()"></main>'
        )
        (dist / "help").mkdir()
        (dist / "help/index.html").write_text("Help page")

    monkeypatch.setattr(site_source, "checkout", checkout)
    monkeypatch.setattr(astro_worker, "build", build)
    monkeypatch.setattr(
        site_publishers,
        "publish",
        lambda target, files, **kw: uploads.append((target, files)),
    )
    return pin, runs, uploads


def _finish(client, key):  # noqa: F811
    for _ in range(250):
        response = client.get(f"{BUILD}/{key}")
        assert response.status_code == 200, response.text
        result = response.json()
        if result["plan"] or result["error"]:
            return result
        time.sleep(0.01)
    pytest.fail("Build failed to finish")


def _review(client, selection=SELECTION):  # noqa: F811
    response = client.post(BUILD, json=selection)
    assert response.status_code == 200, response.text
    key = response.json()["id"]
    result = _finish(client, key)
    assert not result["error"], result
    return key, result["plan"]


def test_publish_single_astro_destination_from_reviewed_build(client, project):  # noqa: F811
    _, runs, uploads = project
    assert _save(_astro()).astro_enabled
    assert client.post(BASE + "/plan", params=SELECTION).status_code == 400
    key, plan = _review(client)
    assert plan["commit"] == COMMIT and plan["files"] == 4
    assert plan["pages"] == ["help/index.html", "index.html"]
    assert not uploads and not runs[0][0].exists()
    route = f"{BUILD}/{key}"
    page = client.get(route + "/preview")
    assert page.status_code == 200
    assert "<style>main{color:green}</style>" in page.text
    assert "data:image/png;base64," in page.text
    assert "evil" not in page.text and "script" not in page.text
    assert page.headers["x-frame-options"] == "SAMEORIGIN"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert "sandbox" in page.headers["content-security-policy"]
    assert "no-store" in page.headers["cache-control"]
    assert "Help page" in client.get(route + "/preview?path=help/index.html").text
    assert client.get(route + "/preview?path=../site.json").status_code == 400
    download = client.get(route + "/download")
    assert "attachment" in download.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    assert files["_astro/export.hash.png"] == media_samples.png()
    assert "site.json" not in files
    params = SELECTION | {"digest": plan["digest"]}
    assert client.post(BASE + "/publish", params=params).status_code == 400
    params["build_id"] = key
    assert (
        client.post(BASE + "/publish", params=params | {"digest": "bad"}).status_code
        == 409
    )
    assert (
        client.post(
            BASE + "/publish",
            params=params,
            content=b"replacement",
            headers={"content-type": "application/zip"},
        ).status_code
        == 400
    )
    assert not uploads
    result = client.post(BASE + "/publish", params=params)
    assert result.status_code == 200, result.text
    assert result.json()["commit"] == COMMIT
    assert client.get(BASE).json()["receipts"]["Live"] == result.json()
    assert len(uploads) == len(runs) == 1 and uploads[0][1] == files
    assert client.post(BASE + "/publish", params=params).status_code == 409
    assert len(uploads) == len(runs) == 1


def test_independent_destinations_no_order_or_cross_publish(client, project):  # noqa: F811
    _, runs, uploads = project
    _save(
        _astro(),
        _astro(
            name="Preview",
            bucket="example-preview",
            public_url="https://preview.example",
        ),
    )
    for name in ("Live", "Preview"):
        selected = dict(name=name, revision=1)
        key, plan = _review(client, selected)
        params = {**selected, "build_id": key, "digest": plan["digest"]}
        if name == "Live":
            assert (
                client.post(
                    BASE + "/publish", params=params | {"name": "Preview"}
                ).status_code
                == 409
            )
        assert client.post(BASE + "/publish", params=params).status_code == 200
    assert [r[1] for r in runs] == ["https://help.example", "https://preview.example"]
    assert [t.bucket for t, _ in uploads] == ["example-public", "example-preview"]
    assert set(client.get(BASE).json()["receipts"]) == {"Live", "Preview"}


def _publish_params(client):  # noqa: F811
    _save(_astro())
    key, plan = _review(client)
    return {**SELECTION, "build_id": key, "digest": plan["digest"], "background": True}


def test_recover_before_the_first_response_without_replaying(client, project):  # noqa: F811
    _, builds, uploads = project
    _save(_astro())
    build_id, upload_id = "abc123ef" * 4, "deadbeef" * 4
    url = BASE + "/publish"
    for bad in ["../path", "0" * 33, "!" * 32]:
        params = {"operation_id": bad}
        assert client.post(BUILD, params=params, json=SELECTION).status_code == 422
        assert (
            client.post(
                url, params={**params, **SELECTION, "digest": "?", "background": True}
            ).status_code
            == 422
        )
    # Intentionally discard both POST responses. The preselected IDs are
    # enough to recover with GET, including an already completed preview.
    params = {"operation_id": build_id}
    client.post(BUILD, params=params, json=SELECTION)
    review = _finish(client, build_id)
    assert review["plan"]["commit"] == COMMIT
    assert client.post(BUILD, params=params, json=SELECTION).status_code == 409
    assert client.get(f"{BUILD}/{build_id}").json()["plan"] == review["plan"]
    params = {
        **SELECTION,
        "operation_id": upload_id,
        "background": True,
        "build_id": build_id,
        "digest": review["plan"]["digest"],
    }
    client.post(url, params=params)
    site_uploads.drain()
    result = client.get(f"{url}/{upload_id}").json()
    assert result["receipt"]["digest"] == review["plan"]["digest"]
    # Another request may be rejected by the plan check. It should not
    # replace the successful result for a disconnected browser.
    client.post(url, params=params | {"operation_id": "a" * 32})
    site_uploads.drain()
    assert client.get(f"{url}/{upload_id}").json()["receipt"] == result["receipt"]
    assert client.post(url, params=params).status_code == 409
    assert len(uploads) == len(builds) == 1


def test_observe_confirmed_upload_without_resending_it(client, project, monkeypatch):  # noqa: F811
    _, builds, _ = project
    params = _publish_params(client)
    started, release = threading.Event(), threading.Event()
    calls = []

    def upload(target, content, *, progress, **kwargs):
        calls.append(target)
        total = sum(map(len, content.values()))
        progress("Uploading website files", 0, len(content), 0, total)
        progress("Uploading website files", 1, len(content), 12, total)
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(site_publishers, "publish", upload)
    path = BASE + "/publish"
    assert client.post(path, params=params | {"digest": "wrong"}).status_code == 409
    response = client.post(path, params=params)
    assert response.status_code == 200
    initial = response.json()
    route = path + "/" + initial["id"]
    try:
        assert started.wait(5)
        poll = client.get(route)
        assert "no-store" in poll.headers["cache-control"]
        status = poll.json()
        assert status["stage"] == "Uploading website files"
        assert status["started_at"] == initial["started_at"]
        assert (
            status["started_at"] <= status["stage_started_at"] <= status["reported_at"]
        )
        assert status["uploaded"] == 1 and status["upload_files"] == 4
        assert (
            status["stage_started_at"]
            <= status["last_progress_at"]
            <= status["reported_at"]
        )
        assert (
            client.get(route).json()["last_progress_at"] == status["last_progress_at"]
        )
        assert status["transferred_bytes"] == 12 < status["upload_bytes"]
        assert not status["error"] and status["receipt"] is None
        assert client.post(path, params=params).status_code == 409
        assert client.get(path + "/other").status_code == 409
        for role, expected in (("admin", 409), ("writer", 403)):

            async def resolve(*_, role=role):
                return auth.Principal(
                    id="another", name="another", role=role, type="human"
                ), None

            with monkeypatch.context() as scoped:
                scoped.setattr(AuthMiddleware, "_resolve", resolve)
                assert client.get(route).status_code == expected
        with monkeypatch.context() as scoped:
            scoped.setenv("MYCELIUM_QUARANTINE", "1")
            assert client.get(route).status_code == 400
    finally:
        release.set()
        site_uploads.drain()
    finished = client.get(route).json()
    assert finished["receipt"] == client.get(BASE).json()["receipts"]["Live"]
    assert finished["receipt"]["commit"] == COMMIT
    assert finished["uploaded"] == 4
    assert finished["transferred_bytes"] == status["upload_bytes"]
    assert client.get(route).json()["receipt"] == finished["receipt"]
    assert client.get(BASE).json()["incomplete"] == []
    site_uploads._uploads[initial["id"]].expires = time.monotonic() - 1
    assert client.get(route).status_code == 409
    assert len(calls) == len(builds) == 1


@pytest.mark.parametrize("failure", ["interrupted", "partial", "crash", "invalidated"])
def test_background_upload_failure_never_reports_success(
    client,  # noqa: F811
    project,
    monkeypatch,
    failure,
):
    params = _publish_params(client)
    attempts = []

    def upload(target, content, *, progress, **kwargs):
        attempts.append(target)
        if failure == "partial":
            progress("Uploading website files", 1, 4, 12, 300)
            raise site_publishers.PublisherError("Some files may have changed.")
        raise RuntimeError("sensitive details")

    monkeypatch.setattr(site_publishers, "publish", upload)
    if failure == "interrupted":
        monkeypatch.setattr(site_uploads._runs, "spawn", lambda *args: None)
    if failure == "invalidated":
        media.set_label(project[0]["id"], None, curator="writer")
    response = client.post(BASE + "/publish", params=params)
    assert response.status_code == 200, response.text
    site_uploads.drain()
    status = client.get(BASE + "/publish/" + response.json()["id"]).json()
    assert status["receipt"] is None and status["error"]
    assert "sensitive" not in status["error"]
    if failure == "partial":
        assert "Some files may have changed" in status["error"]
        assert status["uploaded"] == 1 and status["transferred_bytes"] == 12
        site_uploads._uploads.clear()
        assert client.get(BASE).json()["incomplete"] == ["Live"]
    if failure == "interrupted":
        assert "stopped unexpectedly" in status["error"]
    assert len(attempts) == int(failure in {"partial", "crash"})
    assert client.get(BASE).json()["receipts"] == {}


def test_preview_and_download_reuse_verified_files(client, project, monkeypatch):  # noqa: F811
    _save(_astro())
    key, _ = _review(client)

    def unexpected_read(*args):
        pytest.fail("A preview must not reload originals or unpack the site again")

    monkeypatch.setattr(media, "stored_bytes", unexpected_read)
    monkeypatch.setattr(site_package, "_static_files", unexpected_read)
    assert "data:image/png;base64," in client.get(f"{BUILD}/{key}/preview").text
    download = client.get(f"{BUILD}/{key}/download")
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert archive.read("_astro/export.hash.png") == media_samples.png()


@pytest.mark.parametrize("project", ["template"], indirect=True)
def test_previews_check_pins_used_only_by_the_template(client, project):  # noqa: F811
    pin, _, _ = project
    _save(_astro())
    key, _ = _review(client)
    media.replace_content(pin["id"], media_samples.png(colour=1), actor="author")
    media.confirm_label(pin["id"], curator="author")
    for endpoint in ("preview", "download"):
        response = client.get(f"{BUILD}/{key}/{endpoint}")
        assert response.status_code == 400
        assert "version" in response.text


@pytest.mark.parametrize(
    "change", ["approval", "revision", "destination", "quarantine", "expiry"]
)
def test_do_not_serve_or_confirm_stale_build(
    client,  # noqa: F811
    project,
    library,  # noqa: F811
    monkeypatch,
    change,
):
    pin, runs, uploads = project
    _save(_astro())
    key, plan = _review(client)
    if change == "approval":
        media.set_label(pin["id"], None, curator="author")
    elif change == "revision":
        _write(library, f"![Export](media:{pin['id']})")
    elif change == "destination":
        _save(_astro(public_url="https://different.example"), revision=1)
    elif change == "quarantine":
        monkeypatch.setenv("MYCELIUM_QUARANTINE", "1")
    elif change == "expiry":
        site_builds._current.expires = time.monotonic() - 1
    expected = 409 if change in {"expiry", "destination"} else 400
    for endpoint in ("preview", "download"):
        response = client.get(f"{BUILD}/{key}/{endpoint}")
        assert response.status_code == expected
    params = {**SELECTION, "digest": plan["digest"], "build_id": key}
    assert client.post(BASE + "/publish", params=params).status_code in {400, 409}
    assert len(runs) == 1 and not uploads


def test_build_owner_and_admin_required(client, project, monkeypatch):  # noqa: F811
    _save(_astro())
    key, plan = _review(client)
    for role, code in [("admin", 409), ("writer", 403)]:

        async def resolve(*_, role=role):
            return auth.Principal(
                id="another", name="another", role=role, type="human"
            ), None

        monkeypatch.setattr(AuthMiddleware, "_resolve", resolve)
        for suffix in ("", "/preview", "/download"):
            assert client.get(f"{BUILD}/{key}{suffix}").status_code == code
        params = {**SELECTION, "digest": plan["digest"], "build_id": key}
        assert client.post(BASE + "/publish", params=params).status_code == code
    assert client.post(BUILD, json=SELECTION).status_code == 403


def test_unapproved_or_mismatched_pin_never_sent_to_worker(client, project):  # noqa: F811
    pin, runs, uploads = project
    _save(_astro())
    pin["sha256"] = "f" * 64
    key = client.post(BUILD, json=SELECTION).json()["id"]
    result = _finish(client, key)
    assert "approval" in result["error"] and not result["plan"]
    assert not runs and not uploads
    assert client.get(f"{BUILD}/{key}/download").status_code == 409


def test_simultaneous_build_refused_and_worker_failure_isolated(
    client,  # noqa: F811
    project,
    monkeypatch,
):
    _save(_astro())
    running = threading.Event()
    release = threading.Event()
    roots = []

    def pause(root, url, progress):
        progress("Waiting for the Astro worker", 180)
        roots.append(root)
        running.set()
        release.wait(5)
        raise RuntimeError("sensitive details")

    monkeypatch.setattr(astro_worker, "build", pause)
    started = client.post(BUILD, json=SELECTION).json()
    key = started["id"]
    try:
        assert running.wait(5)
        stage = client.get(f"{BUILD}/{key}").json()
        assert stage["stage"] == "Waiting for the Astro worker"
        assert stage["started_at"] == started["started_at"]
        assert stage["stage_started_at"] >= stage["started_at"]
        assert stage["reported_at"] >= stage["stage_started_at"]
        assert stage["timeout_seconds"] == 180
        assert not stage["error"] and stage["plan"] is None
        assert client.post(BUILD, json=SELECTION).status_code == 409
    finally:
        release.set()
    status = _finish(client, key)
    assert status["error"] and "sensitive" not in status["error"]
    assert "Waiting for the Astro worker" in status["error"]
    assert status["timeout_seconds"] == 0
    assert not roots[0].exists()


def test_missing_build_thread_allows_retry(client, project, monkeypatch):  # noqa: F811
    _save(_astro())
    with monkeypatch.context() as scoped:
        scoped.setattr(site_builds._runs, "spawn", lambda *args: None)
        response = client.post(BUILD, json=SELECTION)
        result = _finish(client, response.json()["id"])
        assert "stopped unexpectedly" in result["error"]
        assert result["plan"] is None
    assert _review(client)[1]["commit"] == COMMIT


def test_worker_off_by_default_other_formats_still_available(
    client,  # noqa: F811
    project,
    monkeypatch,
):
    monkeypatch.delenv("MYCELIUM_ASTRO_IMAGE")
    assert not _save(_astro()).astro_enabled
    assert client.post(BUILD, json=SELECTION).status_code == 400
    _save(_destination(name="Live"), revision=1)
    assert client.post(BUILD, json=dict(name="Live", revision=2)).status_code == 400
    assert (
        client.post(BASE + "/plan", params=dict(name="Live", revision=2)).status_code
        == 200
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"repository": "https://host/project"},
        {"ref": ""},
        {"site_module": "../secrets.ts"},
        {"site_module": "src/../file.ts"},
        {"renderer": "native"},
    ],
)
def test_invalid_build_source(fields):
    with pytest.raises(ValueError):
        site_settings.Destination.model_validate(_astro(**fields))


def test_same_website_requires_shared_build_settings():
    with pytest.raises(ValueError, match="same profile and builder"):
        _save(_astro(), _astro(name="Other", ref="test"))
    with pytest.raises(errors.Conflict):
        site_builds.status("missing", "admin")


def test_preview_does_not_follow_links_or_embed_external_content():
    files = {
        "page/a.html": b'<base href="https://evil.example/"><meta http-equiv="refresh" content="0"><iframe src="/api"></iframe><a href="/api">Home</a><img src="../ok.jpg"><img src="https://evil.example/pixel.png"><style>p{background:url(/ok.jpg)}</style>',
        "ok.jpg": b"test",
    }
    result = site_preview.page(files, "page/a.html")
    assert result.count("data:image/jpeg;base64,") == 2
    for value in ("evil.example", "/api", "iframe", "refresh", "<base"):
        assert value not in result
