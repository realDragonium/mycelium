"""Exercise the standalone operator CLI without loading AWS credentials."""

import base64
import hashlib
import importlib.util
import io
import json
import stat
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "snapshot_docs_site.py"
URI = "s3://example-site/help"
REGION = "eu-west-1"
NOW = datetime(2026, 8, 12, 12, tzinfo=UTC)
HEADERS = dict(
    CacheControl="public, max-age=300",
    ContentDisposition="inline",
    ContentEncoding="gzip",
    ContentLanguage="nl",
    ContentType="text/html; charset=utf-8",
    Expires=NOW,
    Metadata={"build": "earlier"},
    WebsiteRedirectLocation="/new/",
)


class Bucket:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self):
        self.objects = {
            "help/index.html": b"home",
            "help/nl/index.html": b"Dutch page",
            "help/_astro/movie.mp4": b"film" * 300000,
            "help/foo bar": b"",
            "helpful/unrelated": b"neighbor",
        }
        self.reads = []
        self.writes = []
        self.lists = 0
        self.deletes = []
        self.versioning = "Enabled"

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        assert Bucket == "example-site"
        self.lists += 1
        for key, body in self.objects.items():
            if key.startswith(Prefix):
                yield {
                    "Contents": [
                        dict(Key=key, Size=len(body), ETag='"old"', LastModified=NOW)
                    ]
                }
        yield {}

    def get_bucket_versioning(self, *, Bucket):
        assert Bucket == "example-site"
        return {"Status": self.versioning}

    def delete_object(self, *, Bucket, Key, IfMatch):
        assert (Bucket, IfMatch) == ("example-site", '"live"')
        self.deletes.append(Key)
        del self.objects[Key]

    def get_object(self, *, Bucket, Key, IfMatch=None):
        assert Bucket == "example-site" and IfMatch in (None, '"old"')
        self.reads.append(Key)
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        headers = HEADERS if Key == "help/index.html" else {}
        return dict(
            Body=io.BytesIO(self.objects[Key]),
            ContentLength=len(self.objects[Key]),
            ETag='"live"',
            ServerSideEncryption="AES256",
            **headers,
        )

    def put_object(
        self, *, Bucket, Key, Body, ContentLength, ChecksumSHA256, **headers
    ):
        assert Bucket == "example-site"
        assert headers == (HEADERS if Key == "help/index.html" else {})
        content = Body.read()
        assert len(content) == ContentLength
        assert hashlib.sha256(content).digest() == base64.b64decode(ChecksumSHA256)
        self.writes.append(Key)
        self.objects[Key] = content


@pytest.fixture
def cli(monkeypatch):
    spec = importlib.util.spec_from_file_location("snapshot_docs_site", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bucket = Bucket()
    monkeypatch.setattr(module, "_client", lambda region: bucket)
    return module, bucket


def backup(module, file, uri=URI):
    module.main(["backup", uri, "--region", REGION, "--out", str(file)])


def restore(module, file, *flags, target=URI, region=REGION):
    module.main(["restore", str(file), "--target", target, "--region", region, *flags])


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def test_private_snapshot_and_offline_review(cli, tmp_path, capsys):
    module, bucket = cli
    out = tmp_path / "before.zip"
    backup(module, out)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert bucket.lists == 2 and len(bucket.reads) == 4 and not bucket.writes
    assert "helpful/unrelated" not in bucket.reads
    with zipfile.ZipFile(out) as bundle:
        data = json.loads(bundle.read("manifest.json"))
        for i, record in enumerate(data["objects"]):
            raw = bucket.objects[record["key"]]
            assert bundle.read(f"objects/{i}") == raw
            assert record["sha256"] == hashlib.sha256(raw).hexdigest()
    assert sha(out) in capsys.readouterr().out
    for args in (
        ["verify", out],
        ["restore", out, "--target", URI + "/", "--region", REGION],
    ):
        # A plain isolated Python without site-packages can always inspect this backup.
        result = subprocess.run(
            [sys.executable, "-IS", SCRIPT, *args],
            text=True,
            capture_output=True,
            check=True,
        )
        assert sha(out) in result.stdout and "Verified 4 objects" in result.stdout
        if args[0] == "restore":
            assert result.stdout.count("Would overwrite or create") == 4
            assert "--confirm " + sha(out) in result.stdout


def test_restore_root_preserves_headers_restores_html_last_and_keeps_new_keys(
    cli, tmp_path
):
    module, bucket = cli
    out = tmp_path / "backup.zip"
    bucket.objects["index.html"] = b"root"
    before = bucket.objects.copy()
    backup(module, out, "s3://example-site/")
    bucket.objects = {"index.html": b"bad", "new.txt": b"keep me"}
    restore(module, out, "--confirm", sha(out), target="s3://example-site")
    assert bucket.objects == before | {"new.txt": b"keep me"}
    assert bucket.writes[-1] == "index.html"
    assert bucket.writes.index("help/_astro/movie.mp4") < bucket.writes.index(
        "help/index.html"
    )


@pytest.mark.parametrize(
    "change", ["target", "prefix", "region", "confirmation", "sha256", "key", "header"]
)
def test_failed_preflight_cannot_acquire_a_client(cli, tmp_path, monkeypatch, change):
    module, _ = cli
    out = tmp_path / "before.zip"
    backup(module, out)
    if change in {"sha256", "key", "header"}:
        with zipfile.ZipFile(out) as bundle:
            members = {name: bundle.read(name) for name in bundle.namelist()}
        manifest = json.loads(members["manifest.json"])
        last = manifest["objects"][-1]
        if change == "sha256":
            members["objects/3"] = b"new server data"
        if change == "key":
            last["key"] = "elsewhere/index.html"
        if change == "header":
            last["headers"]["ACL"] = "public-read"
        members["manifest.json"] = json.dumps(manifest)
        with zipfile.ZipFile(out, "w") as bundle:
            for name, body in members.items():
                bundle.writestr(name, body)
    monkeypatch.setattr(module, "_client", lambda _: pytest.fail("Contacted AWS"))
    with pytest.raises(SystemExit) as exc:
        restore(
            module,
            out,
            "--confirm",
            "0" * 64 if change == "confirmation" else sha(out),
            target={
                "target": "s3://different/help",
                "prefix": "s3://example-site/help2",
            }.get(change, URI),
            region="us-east-1" if change == "region" else REGION,
        )
    assert exc.value.code == 1


@pytest.mark.parametrize(
    "issue", ["changed", "truncated", "denied", "empty", "exists", "path", "metadata"]
)
def test_unsuccessful_backup_never_leaves_a_partial_zip(
    cli, tmp_path, monkeypatch, issue, capsys
):
    module, bucket = cli
    out = tmp_path / "before.zip"
    get = bucket.get_object

    def read(**kwargs):
        result = get(**kwargs)
        if issue == "changed":
            bucket.objects["help/late"] = b"different"
        if issue == "truncated":
            result["Body"] = io.BytesIO()
        if issue == "denied":
            raise ValueError("private-sdk-details")
        if issue == "metadata":
            result["MissingMeta"] = 1
        return result

    monkeypatch.setattr(bucket, "get_object", read)
    if issue == "exists":
        out.write_bytes(b"old")
    if issue == "empty":
        bucket.objects.clear()
    with pytest.raises(SystemExit) as exc:
        backup(module, out, URI + "/../" if issue == "path" else URI)
    assert exc.value.code == 1
    assert "private-sdk-details" not in capsys.readouterr().err
    if issue == "exists":
        assert out.read_bytes() == b"old"
    else:
        assert not list(tmp_path.iterdir())
    assert not bucket.writes


@pytest.fixture
def rollout(cli, tmp_path, capsys):
    from mycelium.docgen import site

    module, bucket = cli
    out = tmp_path / "before.zip"
    release = tmp_path / "release.zip"
    backup(module, out)
    files = {
        "index.html": b"new home",
        "nl/index.html": b"new Dutch page",
        "_astro/extra.mp4": b"new video",
        "new/index.html": b"new page",
        "absent.txt": b"already gone",
        "edited.txt": b"old",
    }
    release.write_bytes(site.archive(files))
    bucket.objects.update({"help/" + name: body for name, body in files.items()})
    del bucket.objects["help/absent.txt"]
    bucket.objects.update({"help/edited.txt": b"new", "help/unrelated.txt": b"keep me"})
    restore(module, out, "--confirm", sha(out))
    bucket.reads.clear()
    capsys.readouterr()
    args = [
        "cleanup",
        str(out),
        "--release",
        str(release),
        "--target",
        URI,
        "--region",
        REGION,
    ]
    module.main(args)
    plan = capsys.readouterr().out
    assert "4 release-only keys" in plan and "'help/new/index.html'" in plan
    assert "'help/index.html'" not in plan and "'help/unrelated.txt'" not in plan
    assert not bucket.reads and not bucket.deletes
    digest = plan.split("--confirm ")[1].strip()
    assert len(digest) == 64 and digest not in (sha(out), sha(release))
    return args + ["--confirm", digest]


def test_cleanup_after_restore_only_hides_unchanged_release_extras(
    cli, rollout, capsys
):
    module, bucket = cli
    module.main(rollout)
    result = capsys.readouterr().out
    assert "Already missing 'help/absent.txt'" in result
    assert "Preserving changed object 'help/edited.txt'" in result
    assert bucket.deletes == ["help/_astro/extra.mp4", "help/new/index.html"]
    assert bucket.objects["help/index.html"] == b"home"
    assert bucket.objects["help/nl/index.html"] == b"Dutch page"
    assert bucket.objects["help/edited.txt"] == b"new"
    assert "help/unrelated.txt" not in bucket.reads
    assert "help/nl/index.html" not in bucket.reads
    module.main(rollout)
    assert len(bucket.deletes) == 2


@pytest.mark.parametrize(
    "issue", ["region", "target", "prefix", "snapshot", "release", "confirmation"]
)
def test_cleanup_is_bound_to_both_approved_artifacts_and_target(
    cli, rollout, issue, monkeypatch
):
    module, bucket = cli
    if issue in {"snapshot", "release"}:
        # A ZIP comment changes the input digest without damaging any objects.
        with zipfile.ZipFile(rollout[1 if issue == "snapshot" else 3], "a") as bundle:
            bundle.comment = b"changed"
    else:
        pos, value = {
            "target": (5, "s3://elsewhere/help"),
            "prefix": (5, URI + "/x"),
            "region": (7, "us-east-1"),
            "confirmation": (-1, sha(Path(rollout[1]))),
        }[issue]
        rollout[pos] = value
    monkeypatch.setattr(module, "_client", lambda _: pytest.fail("Contacted AWS"))
    with pytest.raises(SystemExit) as exc:
        module.main(rollout)
    assert exc.value.code == 1 and not bucket.deletes


@pytest.mark.parametrize(
    "issue", ["missing-index", "wrong-index", "suspended", "wildcard", "race"]
)
def test_cleanup_fails_closed(cli, rollout, monkeypatch, issue):
    module, bucket = cli
    if issue == "missing-index":
        del bucket.objects["help/index.html"]
    elif issue == "wrong-index":
        bucket.objects["help/index.html"] = b"live"
    elif issue == "suspended":
        bucket.versioning = "Suspended"
    elif issue == "wildcard":
        get = bucket.get_object

        def wildcard(**kwargs):
            result = get(**kwargs)
            if kwargs["Key"].endswith(".mp4"):
                result["ETag"] = "*"
            return result

        monkeypatch.setattr(bucket, "get_object", wildcard)
    elif issue == "race":

        def conflict(**kwargs):
            assert kwargs == dict(
                Bucket="example-site", Key="help/_astro/extra.mp4", IfMatch='"live"'
            )
            bucket.objects[kwargs["Key"]] = b"concurrent edit"
            raise RuntimeError("Precondition failed")

        monkeypatch.setattr(bucket, "delete_object", conflict)
    with pytest.raises(SystemExit) as exc:
        module.main(rollout)
    assert exc.value.code == 1 and not bucket.deletes
    if issue == "race":
        assert bucket.objects["help/_astro/extra.mp4"] == b"concurrent edit"


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "/absolute",
        "a//b",
        "x%2fy",
        "a\\b",
        "é" * 510,
        "site.json",
        "symlink",
        "duplicate",
        "missing-index",
    ],
)
def test_cleanup_rejects_bad_release_even_in_dry_run(cli, rollout, name, monkeypatch):
    module, _ = cli
    with zipfile.ZipFile(rollout[3], "w") as bundle:
        if name != "missing-index":
            bundle.writestr("index.html", b"home")
        if name == "symlink":
            entry = zipfile.ZipInfo("link")
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(entry, b"target")
        elif name == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                bundle.writestr("index.html", b"another page")
        else:
            bundle.writestr(name, b"other")
    monkeypatch.setattr(module, "_client", lambda _: pytest.fail("Contacted AWS"))
    with pytest.raises(SystemExit) as exc:
        module.main(rollout[:-2])
    assert exc.value.code == 1
