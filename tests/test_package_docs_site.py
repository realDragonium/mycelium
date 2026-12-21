"""Run the standalone packaging helper as an operator would."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mycelium.docgen import site_package

SCRIPT = Path(__file__).parents[1] / "scripts" / "package_docs_site.py"
MEDIA = "med_0123456789ab"
CLIP = b"reviewed recording"
PIN = dict(
    id=MEDIA, version=3, asset="clip.mp4", sha256=hashlib.sha256(CLIP).hexdigest()
)
TOKEN = "temporary-test-token"


def _run(root, command, *args, success=True):
    result = subprocess.run(
        [sys.executable, "-I", SCRIPT, command, "--root", root, *args],
        cwd=root,
        env={**os.environ, "MYCELIUM_TOKEN": TOKEN},
        text=True,
        capture_output=True,
    )
    assert TOKEN not in result.stdout + result.stderr
    assert (result.returncode == 0) == success, result.stderr
    return result.stderr


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "docs"
    sources = root / "sources/section"
    sources.mkdir(parents=True)
    (sources / "article.json").write_text(
        json.dumps(
            {
                "documents": {
                    "en-GB": {"id": "gdc_000000000001", "revision": 2, "media": [PIN]},
                    "nl-NL": {"id": "gdc_000000000002", "revision": 1, "media": [PIN]},
                },
                "statements": [{"id": "stm_private", "text": "Private background."}],
            }
        )
    )
    (sources / "other.json").write_text(
        json.dumps(
            {
                "other": [
                    {
                        "kind": "media",
                        "ref": "med_000000000002",
                        "used_for": "legacy.png",
                    }
                ]
            }
        )
    )
    assets = root / "dist/_astro"
    assets.mkdir(parents=True)
    (assets / "legacy.hash.png").write_bytes(b"static image")
    (assets / "clip.hash.mp4").write_bytes(CLIP)
    (root / "dist/index.html").write_bytes(
        b'<video src="_astro/clip.hash.mp4" controls></video>'
    )
    return root


def test_package_is_consumable_and_does_not_ship_private_sources_or_video(checkout):
    out = checkout.parent / "release.zip"
    _run(checkout, "package", "--out", out)
    manifest, files = site_package._unpack(out.read_bytes())
    assert len(manifest.documents) == 2
    assert {p.locale for p in manifest.media} == {"en-GB", "nl-NL"}
    assert all(
        p.path == "_astro/clip.hash.mp4"
        and p.id == MEDIA
        and p.version == 3
        and p.sha256 == PIN["sha256"]
        for p in manifest.media
    )
    assert set(files) == {"index.html", "_astro/legacy.hash.png"}
    with zipfile.ZipFile(out) as bundle:
        assert b"Private background" not in bundle.read("site.json")
        assert "dist/_astro/clip.hash.mp4" not in bundle.namelist()


@pytest.mark.parametrize(
    "case", ["missing", "video", "private", "symlink", "unsafe", "unpinned"]
)
def test_invalid_builds_do_not_leave_an_archive(checkout, case):
    out = checkout.parent / "release.zip"
    dist = checkout / "dist"
    if case == "missing":
        (dist / "_astro/clip.hash.mp4").unlink()
    if case == "video":
        (dist / "unapproved.webm").write_bytes(b"unknown")
    if case == "private":
        (dist / "index.html").write_text(f"/api/media/{MEDIA}/content")
    if case == "symlink":
        (dist / "other").symlink_to(checkout / "sources")
    if case == "unsafe":
        source = checkout / "sources/section/article.json"
        source.write_text(source.read_text().replace("clip.mp4", "../clip.mp4"))
    if case == "unpinned":
        (dist / "_astro/clip.hash.mp4").write_bytes(b"changed")
    _run(checkout, "package", "--out", out, success=False)
    assert not out.exists()


@pytest.fixture
def server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers["Authorization"]))
            if self.path.startswith("/redirect/"):
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b"wrong" if self.path.startswith("/wrong/") else CLIP)

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.02}
        )
        worker.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}", requests
        finally:
            httpd.shutdown()
            worker.join()


def test_hydrate_only_writes_verified_ignored_assets_once(checkout, server):
    url, requests = server
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    error = _run(checkout, "hydrate", "--server", url, success=False)
    assert "ignored by Git" in error and not requests
    (checkout / ".gitignore").write_text("/src/assets/*.mp4\n")
    _run(checkout, "hydrate", "--server", url)
    target = checkout / "src/assets/clip.mp4"
    assert target.read_bytes() == CLIP
    _run(checkout, "hydrate", "--server", url)
    target.write_bytes(b"local edit")
    _run(checkout, "hydrate", "--server", url, success=False)
    assert target.read_bytes() == b"local edit"
    assert requests == [(f"/api/media/{MEDIA}/content", f"Bearer {TOKEN}")]


@pytest.mark.parametrize("path", ["/redirect", "/wrong"])
def test_hydrate_fails_on_redirect_or_digest_mismatch(checkout, server, path):
    url, requests = server
    _run(checkout, "hydrate", "--server", url + path, success=False)
    assert len(requests) == 1
    assert not (checkout / "src/assets/clip.mp4").exists()


def test_no_credentials_in_url_or_insecure_remote_http(checkout):
    for url in [
        "https://user:secret@example.com",
        "http://example.com",
        "https://example.com/?secret",
    ]:
        error = _run(checkout, "hydrate", "--server", url, success=False)
        assert "secret" not in error
        assert "HTTPS" in error
