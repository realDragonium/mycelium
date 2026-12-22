"""Website deployment across the UI boundary, saved settings and real media."""

import hashlib
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

import media_samples
from docgen_corpus import db  # noqa: F401
from mycelium import auth, errors, media, prompt_store, site_settings
from mycelium.docgen import site, site_package, site_publishers, site_uploads
from mycelium.docgen import site_deployments as sites
from mycelium.http import create_app
from mycelium.http.authentication import AuthMiddleware
from mycelium.http.site_deployments import BASE
from test_public_site import PROFILE, _image, _write, library  # noqa: F401


def _destination(**fields):
    return dict(
        dict(
            name="Public help",
            profile=PROFILE,
            renderer="native",
            title="Help",
            provider="aws",
            connection=site_settings.AWS,
            bucket="example-public",
            region="eu-west-1",
            public_url="https://help.example",
        ),
        **fields,
    )


def _save(*destinations, revision=0):
    return sites.save(
        site_settings.Settings.model_validate(
            {"revision": revision, "destinations": list(destinations)}
        )
    )


@pytest.fixture
def client(monkeypatch, library):  # noqa: F811
    async def resolve(*_):
        return auth.LOCAL_ADMIN, None

    monkeypatch.setattr(AuthMiddleware, "_resolve", resolve)
    # TestClient dispatches handlers on different threads.
    from mycelium import drafts_store, media_store, store

    for module, name in [
        (prompt_store, "connection"),
        (store, "substrate_connection"),
        (drafts_store, "connection"),
        (media_store, "connection"),
        (media_store, "blobs"),
    ]:
        value = getattr(module, name)()
        monkeypatch.setattr(module, name, lambda v=value: v)
    return TestClient(create_app())


def test_settings_and_native_http_flow(client, library, monkeypatch):  # noqa: F811
    state = client.get(BASE).json()
    assert state["revision"] == 0 and state["destinations"] == []
    assert state["profiles"] == [PROFILE]
    selected = {"revision": 0, "destinations": [_destination()]}
    assert client.put(BASE, json=selected).json()["revision"] == 1
    assert client.put(BASE, json=selected).status_code == 409
    params = {"name": "Public help", "revision": 1}
    calls = []
    monkeypatch.setattr(site_publishers, "check", lambda target: target.bucket)
    monkeypatch.setattr(
        site_publishers, "publish", lambda *a, **k: calls.append((a, k))
    )
    assert (
        client.post(BASE + "/check", json=params).json()["message"] == "example-public"
    )
    assert client.post(BASE + "/plan", params=params).status_code == 400
    _write(library)
    plan = client.post(BASE + "/plan", params=params).json()
    assert plan["added"] == plan["files"] == 5
    assert not calls
    params["digest"] = plan["digest"]
    published = client.post(BASE + "/publish", params=params)
    assert published.status_code == 200, published.text
    assert published.json()["digest"] == plan["digest"]
    assert client.get(BASE).json()["receipts"]["Public help"] == published.json()
    assert client.post(BASE + "/publish", params=params).status_code == 409
    assert len(calls) == 1
    assert "how-to/export.html" in calls[0][0][1]
    assert (
        client.put(BASE, json={"revision": 1, "destinations": []}).json()[
            "destinations"
        ]
        == []
    )
    assert client.post(BASE + "/publish", params=params).status_code == 409


def test_non_admin_cannot_configure_check_or_release(client, monkeypatch):
    async def resolve(*_):
        return auth.Principal(id="w", name="w", role="writer", type="human"), None

    monkeypatch.setattr(AuthMiddleware, "_resolve", resolve)
    assert client.get(BASE).status_code == 403
    assert client.put(BASE, json={"revision": 0, "destinations": []}).status_code == 403
    params = {"name": "docs", "revision": 0}
    assert client.post(BASE + "/check", json=params).status_code == 403
    for action in ("plan", "publish"):
        assert (
            client.post(
                f"{BASE}/{action}", params={**params, "digest": "bad"}
            ).status_code
            == 403
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"provider": "unknown"},
        {"profile": "retired"},
        {"bucket": "../storage"},
        {"secret": "do not persist"},
        {"connection": "unknown"},
        {"prefix": "../x"},
        {"distribution_id": "a/b"},
        {"region": ""},
        {"public_url": "https://name:key@host"},
    ],
)
def test_reject_bad_settings(client, bad):
    response = client.put(
        BASE, json={"revision": 0, "destinations": [_destination(**bad)]}
    )
    assert response.status_code in (400, 422)
    assert client.get(BASE).json()["revision"] == 0


def test_protect_storage_and_credentials(library, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MYCELIUM_MEDIA_STORE", "s3://example-public/private")
    with pytest.raises(ValueError, match="separate bucket"):
        _save(_destination())
    monkeypatch.delenv("MYCELIUM_MEDIA_STORE")
    monkeypatch.setenv(
        "MYCELIUM_SITE_CONNECTIONS",
        json.dumps(
            {
                "Static": dict(
                    endpoint="https://objects.example",
                    access_key_env="OBJECT_ID",
                    secret_key_env="OBJECT_SECRET",
                )
            }
        ),
    )
    alt = _destination(name="Staging", connection="Static", provider="s3")
    result = _save(_destination(), alt)
    assert len(result.destinations) == 2
    assert "OBJECT_" not in result.model_dump_json()
    assert "objects.example" not in result.model_dump_json()
    with pytest.raises(ValueError, match="overlapping"):
        _save(_destination(), _destination(name="Another", prefix="subdir"), revision=1)
    monkeypatch.delenv("MYCELIUM_SITE_CONNECTIONS")
    with pytest.raises(ValueError, match="compatible connection"):
        sites.plan("Staging", 1, None)
    assert _save(alt, revision=1).revision == 2
    assert _save(revision=2).destinations == []


def test_config_and_content_bound_to_confirmation(library, monkeypatch):  # noqa: F811
    _save(_destination())
    _write(library)
    plan = sites.plan("Public help", 1, None)
    _write(library, slug="second")
    with pytest.raises(errors.Conflict, match="Review changes"):
        sites.publish("Public help", 1, None, plan.digest, "me")
    _save(_destination(bucket="example-staging"), revision=1)
    with pytest.raises(errors.Conflict, match="settings changed"):
        sites.publish("Public help", 1, None, plan.digest, "me")
    monkeypatch.setenv("MYCELIUM_QUARANTINE", "1")
    with pytest.raises(ValueError, match="quarantine"):
        sites.check("Public help", 2)
    with pytest.raises(ValueError, match="quarantine"):
        sites.publish("Public help", 2, None, plan.digest, "me")


def test_exact_target_cleanup_and_failed_upload(library, monkeypatch):  # noqa: F811
    _save(_destination())
    files = {"index.html": b"One", "old.html": b"Old", "_astro/shared.js": b"keep"}
    monkeypatch.setattr(site, "render_public", lambda *a, **k: files)

    def upload(target, content, *, previous, **kwargs):
        with pytest.raises(errors.Conflict, match="in progress"):
            _save(revision=1)
        if previous:
            raise site_publishers.PublisherError("failed")

    monkeypatch.setattr(site_publishers, "publish", upload)
    first = sites.publish(
        "Public help", 1, None, sites.plan("Public help", 1, None).digest, "me"
    )
    files = {"index.html": b"Two", "new.html": b"New"}
    _save(_destination(distribution_id="ABCD"), revision=1)
    plan = sites.plan("Public help", 2, None)
    assert plan.added == plan.changed == plan.removed == 1
    assert plan.removals == ["old.html"]
    with pytest.raises(ValueError, match="failed"):
        sites.publish("Public help", 2, None, plan.digest, "me")
    assert sites.view().receipts["Public help"] == first
    _save(_destination(prefix="staging"), revision=2)
    assert sites.plan("Public help", 3, None).removals == []


def _zip(manifest, files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("site.json", json.dumps(manifest))
        for path, data in files.items():
            archive.writestr(path, data)
    return out.getvalue()


def _package(library):  # noqa: F811
    item = _image()
    document = _write(library, f"![Export](media:{item})")
    pin = dict(
        id=item,
        version=1,
        locale="en-GB",
        sha256=hashlib.sha256(media_samples.png()).hexdigest(),
        path="_astro/view.png",
    )
    return {
        "documents": [dict(id=document, revision=1, locale="en-GB")],
        "media": [pin],
    }, {"dist/index.html": b'<img src="_astro/view.png">'}


@pytest.mark.parametrize("renderer", ["native", "bundle"])
def test_publish_progress_for_non_astro_website(
    client,  # noqa: F811
    library,  # noqa: F811
    monkeypatch,
    renderer,
):
    _save(_destination(renderer=renderer))
    monkeypatch.setattr(site_uploads, "_uploads", {})
    options = {}
    if renderer == "bundle":
        options = {
            "headers": {"content-type": "application/zip"},
            "content": _zip(*_package(library)),
        }
    else:
        _write(library)
    params = {"name": "Public help", "revision": 1}
    files = {}

    class Bucket:
        def put_object(self, *, Key, Body, **kwargs):
            files[Key] = Body

    monkeypatch.setattr(site_publishers, "_clients", lambda *a, **kw: (Bucket(), None))
    plan = client.post(BASE + "/plan", params=params, **options).json()
    for digest in ("stale", plan["digest"]):
        response = client.post(
            BASE + "/publish",
            params={**params, "digest": digest, "background": True},
            **options,
        )
        assert response.status_code == 200
        site_uploads.drain()
        result = client.get(BASE + "/publish/" + response.json()["id"]).json()
        if digest == "stale":
            assert "no longer match" in result["error"]
            assert not files and not result["receipt"]
    assert not result["error"]
    assert result["receipt"]["digest"] == plan["digest"]
    assert result["uploaded"] == len(files) == plan["added"]
    assert (
        result["transferred_bytes"]
        == sum(map(len, files.values()))
        == plan["upload_bytes"]
    )


def test_package_rehydrates_media_and_rechecks_label(client, library, monkeypatch):  # noqa: F811
    _save(_destination(renderer="bundle"))
    manifest, files = _package(library)
    data = _zip(manifest, files)
    params = {"name": "Public help", "revision": 1}
    headers = {"content-type": "application/zip"}

    def post(action):
        return client.post(
            BASE + "/" + action, content=data, headers=headers, params=params
        )

    response = post("plan")
    assert response.status_code == 200, response.text
    params["digest"] = response.json()["digest"]
    uploads = []
    monkeypatch.setattr(
        site_publishers, "publish", lambda _, content, **kw: uploads.append(content)
    )
    assert post("publish").status_code == 200
    assert uploads == [
        {"index.html": files["dist/index.html"], "_astro/view.png": media_samples.png()}
    ]
    params["digest"] = post("plan").json()["digest"]
    media.set_label(manifest["media"][0]["id"], None, curator="writer")
    assert post("publish").status_code == 400
    assert len(uploads) == 1
    monkeypatch.setattr("mycelium.http.site_deployments.MAX_UPLOAD", 10)
    assert post("plan").status_code == 413


@pytest.mark.parametrize(
    "bad",
    [
        "sha256",
        "version",
        "path",
        "locale",
        "source",
        "missing",
        "private",
        "video",
        "zip",
        "revision",
    ],
)
def test_invalid_bundle_cannot_publish(library, bad):  # noqa: F811
    _save(_destination(renderer="bundle"))
    manifest, files = _package(library)
    pin = manifest["media"][0]
    if bad == "sha256":
        pin["sha256"] = "0" * 64
    if bad == "version":
        pin["version"] = 2
    if bad == "path":
        pin["path"] = "../escape.png"
    if bad == "locale":
        pin["locale"] = "nl"
    if bad == "source":
        files["sources/page.json"] = b"{}"
    if bad == "missing":
        manifest["media"] = []
    if bad == "private":
        files["dist/index.html"] = b"/api/media/private"
    if bad == "video":
        files["dist/movie.mp4"] = b"raw"
    if bad == "revision":
        manifest["documents"][0]["revision"] = 2
    with pytest.raises(ValueError):
        sites.plan("Public help", 1, b"bad" if bad == "zip" else _zip(manifest, files))


def test_expanded_size_limit(monkeypatch):
    monkeypatch.setattr(site_package, "MAX_RELEASE", 10)
    with pytest.raises(ValueError, match="expanded"):
        site_package._unpack(_zip({}, {"dist/index.html": b"a" * 11}))


def test_partial_upload_does_not_orphan_a_new_page(library, monkeypatch):  # noqa: F811
    _save(_destination())
    files = {"index.html": b"home", "extra.html": b"extra", "failed.html": b"failed"}
    monkeypatch.setattr(site, "render_public", lambda *a, **k: files)

    def interrupted(*args, **kwargs):
        raise site_publishers.PublisherError("interrupted", uploaded=["extra.html"])

    monkeypatch.setattr(site_publishers, "publish", interrupted)
    preview = sites.plan("Public help", 1, None)
    with pytest.raises(site_publishers.PublisherError):
        sites.publish("Public help", 1, None, preview.digest, "admin")
    assert not sites.view().receipts
    files = {"index.html": b"home"}
    assert sites.plan("Public help", 1, None).removals == ["extra.html"]


def test_private_paths_never_leak(library):  # noqa: F811
    _save(_destination(renderer="bundle"))
    manifest, files = _package(library)
    for name in (
        "sources/page.json",
        "site.json",
        "site-report.html",
        "images-wanted.html",
    ):
        with pytest.raises(ValueError):
            sites.plan(
                "Public help", 1, _zip(manifest, files | {"dist/" + name: b"bad"})
            )
    pin = manifest["media"][0]
    pin["path"] = pin["id"] + ".png"
    with pytest.raises(ValueError, match="path"):
        sites.plan("Public help", 1, _zip(manifest, files))


def test_changed_service_cannot_overlap_after_save(library, monkeypatch):  # noqa: F811
    services = {
        label: dict(
            endpoint="https://" + label + ".example",
            access_key_env="OBJ_ID",
            secret_key_env="OBJ_SECRET",
        )
        for label in ("one", "two")
    }
    monkeypatch.setenv("MYCELIUM_SITE_CONNECTIONS", json.dumps(services))
    _save(
        *[
            _destination(name=label, provider="s3", connection=label)
            for label in services
        ]
    )
    services["one"] = services["two"]
    monkeypatch.setenv("MYCELIUM_SITE_CONNECTIONS", json.dumps(services))
    with pytest.raises(ValueError, match="overlapping"):
        sites.plan("one", 1, None)
