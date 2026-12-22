"""Back up and restore the current objects of a dedicated AWS S3 website.

Pause other publishers. Use AWS_PROFILE or the normal SDK credentials. Only
backup and confirmed operations require boto3. Keep the ZIP private and record
its SHA-256 separately. Restore overwrites every captured key with its original
HTTP headers and user metadata. It never deletes newer keys. After restoring,
optional cleanup withdraws matching release-only files in a versioned bucket.
Use the full ZIP downloaded for that release. Invalidate the CDN separately.
This content backup excludes versions, permissions, tags and bucket settings.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib
import json
import os
import re
import stat
import tempfile
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

FORMAT = "mycelium-s3-site-v1"
HEADERS = {
    "CacheControl",
    "ContentDisposition",
    "ContentEncoding",
    "ContentLanguage",
    "ContentType",
    "Expires",
    "Metadata",
    "WebsiteRedirectLocation",
}


class SnapshotError(Exception):
    """An operator-facing error without credentials or raw SDK responses."""


def _target(uri: str, region: str) -> tuple[str, str]:
    match = re.fullmatch(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])(?:/(.*))?", uri)
    if not match or ".." in match[1] or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", region):
        raise SnapshotError(
            "Provide s3://bucket or s3://bucket/prefix and an AWS region."
        )
    prefix = (match[2] or "").removesuffix("/")
    if match[2] == "/" or (
        prefix
        and any(
            not re.fullmatch(r"[\w-][\w .-]*", part) or part.endswith((".", " "))
            for part in prefix.split("/")
        )
    ):
        raise SnapshotError(
            "Use a relative site prefix without empty or hidden segments."
        )
    return match[1], prefix + "/" if prefix else ""


def _client(region: str) -> Any:
    try:
        session = importlib.import_module("boto3").Session()
        config = importlib.import_module("botocore.config").Config
    except ModuleNotFoundError:
        raise SnapshotError("Install boto3 or use the Mycelium s3 extra.") from None
    return session.client(
        "s3", region_name=region, config=config(ignore_configured_endpoint_urls=True)
    )


def _inventory(
    client: Any, bucket: str, prefix: str
) -> dict[str, tuple[int, str, datetime]]:
    paginator = client.get_paginator("list_objects_v2")
    return {
        item["Key"]: (item["Size"], item["ETag"], item["LastModified"])
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix)
        for item in page.get("Contents", [])
    }


def _capture(bundle: zipfile.ZipFile, region: str, bucket: str, prefix: str) -> None:
    client = _client(region)
    before = _inventory(client, bucket, prefix)
    if not before:
        raise SnapshotError("No objects found. Check the bucket and prefix.")
    objects = []
    for index, key in enumerate(sorted(before)):
        size, etag, _ = before[key]
        if size > 5_000_000_000:
            raise SnapshotError(
                "A website object exceeds the single PUT restore limit."
            )
        response = client.get_object(Bucket=bucket, Key=key, IfMatch=etag)
        digest = hashlib.sha256()
        # Never use an S3 key as a filesystem or ZIP path.
        with (
            closing(response["Body"]) as body,
            bundle.open(f"objects/{index}", "w", force_zip64=True) as output,
        ):
            while chunk := body.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
        if response.get("MissingMeta"):
            raise SnapshotError(f"S3 omitted user metadata for {key!r}.")
        headers = {k: response[k] for k in HEADERS if k in response}
        if "Expires" in headers:
            headers["Expires"] = headers["Expires"].isoformat()
        objects.append(
            dict(key=key, size=size, sha256=digest.hexdigest(), headers=headers)
        )
    if before != _inventory(client, bucket, prefix):
        raise SnapshotError(
            "Website changed while backing up. Pause other writers and retry."
        )
    manifest = dict(
        format=FORMAT,
        bucket=bucket,
        prefix=prefix,
        region=region,
        captured_at=datetime.now(UTC).isoformat(),
        objects=objects,
    )
    bundle.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))


def _sha256(body: IO[bytes]) -> str:
    digest = hashlib.sha256()
    while chunk := body.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _verify(bundle: zipfile.ZipFile) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(bundle.read("manifest.json"))
    bucket, prefix = _target(
        f"s3://{manifest['bucket']}/{manifest['prefix']}", manifest["region"]
    )
    items = manifest["objects"]
    if (
        manifest["format"] != FORMAT
        or (bucket, prefix) != (manifest["bucket"], manifest["prefix"])
        or not isinstance(items, list)
        or not items
        or len(bundle.filelist) != len(items) + 1
    ):
        raise SnapshotError("Invalid snapshot manifest.")
    seen = set()
    for i, item in enumerate(items):
        key = item["key"]
        if not key.startswith(prefix) or not key or key in seen:
            raise SnapshotError("Invalid or duplicate snapshot key.")
        seen.add(key)
        headers = item["headers"]
        if not isinstance(headers, dict) or headers.keys() - HEADERS:
            raise SnapshotError("Invalid snapshot HTTP headers.")
        if "Expires" in headers:
            headers["Expires"] = datetime.fromisoformat(headers["Expires"])
        member = bundle.getinfo(f"objects/{i}")
        with bundle.open(member) as body:
            digest = _sha256(body)
        if member.file_size != item["size"] or digest != item["sha256"]:
            raise SnapshotError(f"Size or SHA-256 mismatch for {key!r}.")
    return manifest


def _restore(
    bundle: zipfile.ZipFile, data: dict[str, Any], args: argparse.Namespace, sha: str
) -> None:
    bucket, prefix = data["bucket"], data["prefix"]
    if args.confirm is not None and args.confirm != sha:
        raise SnapshotError("Confirmation must match the verified snapshot SHA-256.")

    def order(index: int) -> int:
        key = data["objects"][index]["key"]
        return (
            2 if key == prefix + "index.html" else int(key.endswith((".html", ".htm")))
        )

    indices = sorted(range(len(data["objects"])), key=order)
    if args.confirm is None:
        for i in indices:
            print("Would overwrite or create", repr(data["objects"][i]["key"]))
        print(f"Dry run only. No deletes. To write these objects, add --confirm {sha}")
        return
    client = _client(args.region)
    for i in indices:
        item = data["objects"][i]
        with bundle.open(f"objects/{i}") as body:
            client.put_object(
                Bucket=bucket,
                Key=item["key"],
                Body=body,
                ContentLength=item["size"],
                ChecksumSHA256=base64.b64encode(bytes.fromhex(item["sha256"])).decode(),
                **item["headers"],
            )
    print("Restored captured keys. Check newer keys separately and refresh the CDN.")


def _release(path: Path, prefix: str) -> tuple[str, dict[str, tuple[int, str]]]:
    """Read the full public site ZIP, never a thin deployment package."""
    files: dict[str, tuple[int, str]] = {}
    total = 0
    with path.open("rb") as source:
        if os.fstat(source.fileno()).st_size > 288 * 1024 * 1024:
            raise SnapshotError("The release ZIP exceeds 288 MiB.")
        sha = hashlib.file_digest(source, "sha256").hexdigest()
        with zipfile.ZipFile(source) as bundle:
            for index, info in enumerate(bundle.infolist(), 1):
                name = info.filename
                key = prefix + name
                total += info.file_size
                if index > 10_000 or total > 256 * 1024 * 1024:
                    raise SnapshotError("The release exceeds 10,000 files or 256 MiB.")
                if (
                    info.orig_filename != name
                    or key in files
                    or len(key.encode()) > 1024
                    or name == "site.json"
                    or name.startswith("sources/")
                    or info.flag_bits & 1
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                    or info.compress_type
                    not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or any(
                        not re.fullmatch(r"[\w-][\w .-]*", part)
                        or part.endswith((".", " "))
                        for part in name.split("/")
                    )
                ):
                    raise SnapshotError("Unsafe or duplicate file in the release ZIP.")
                with bundle.open(info) as body:
                    files[key] = (info.file_size, _sha256(body))
    if not files.get(prefix + "index.html", (0, ""))[0]:
        raise SnapshotError("Use the full Download site ZIP with a root index.html.")
    return sha, files


def _live_etag(
    client: Any, bucket: str, key: str, expected: tuple[int, str]
) -> str | None:
    """Return only the ETag from the GET whose bytes we verified."""
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except client.exceptions.NoSuchKey:
        print("Already missing", repr(key))
        return None
    size, sha = expected
    with closing(response["Body"]) as body:
        if response["ContentLength"] != size or _sha256(body) != sha:
            print("Preserving changed object", repr(key))
            return None
    etag = response.get("ETag")
    if not isinstance(etag, str) or not re.fullmatch(r'"[a-zA-Z0-9._-]+"', etag):
        raise SnapshotError(f"Missing or invalid ETag for {key!r}.")
    return etag


def _cleanup(data: dict[str, Any], args: argparse.Namespace, sha: str) -> None:
    bucket, prefix = data["bucket"], data["prefix"]
    old = {item["key"]: (item["size"], item["sha256"]) for item in data["objects"]}
    index = prefix + "index.html"
    if index not in old or not old[index][0]:
        raise SnapshotError("Cleanup needs a snapshot with a non-empty root index.")
    release_sha, files = _release(args.release, prefix)
    digest = hashlib.sha256(f"cleanup-v1:{sha}:{release_sha}".encode()).hexdigest()
    extras = sorted(files.keys() - old.keys())
    print(f"Release SHA-256 {release_sha}\n{len(extras)} release-only keys")
    if args.confirm is None:
        for key in extras:
            print("Eligible if unchanged", repr(key))
        print(f"Offline dry run. After restore, repeat with --confirm {digest}")
        return
    if args.confirm != digest:
        raise SnapshotError("Confirmation must match this snapshot and release ZIP.")
    client = _client(args.region)
    if client.get_bucket_versioning(Bucket=bucket).get("Status") != "Enabled":
        raise SnapshotError("Cleanup requires enabled S3 bucket versioning.")
    if not _live_etag(client, bucket, index, old[index]):
        raise SnapshotError("Restore the snapshot index.html before cleanup.")
    removed = 0
    for key in extras:
        if etag := _live_etag(client, bucket, key, files[key]):
            # Only hide the current version. Never delete a specific version
            # or fall back to an unconditional request after a conflict.
            client.delete_object(Bucket=bucket, Key=key, IfMatch=etag)
            print("Withdrew", repr(key))
            removed += 1
    print(f"Withdrew {removed} of {len(extras)} release-only keys. Refresh the CDN.")


def _inspect(path: Path, args: argparse.Namespace) -> None:
    with path.open("rb") as source:
        sha = hashlib.file_digest(source, "sha256").hexdigest()
        with zipfile.ZipFile(source) as bundle:
            data = _verify(bundle)
            count = len(data["objects"])
            size = sum(item["size"] for item in data["objects"])
            print(
                f"Verified {count} objects ({size} bytes) from "
                f"s3://{data['bucket']}/{data['prefix']} in {data['region']}."
            )
            print(f"Captured {data['captured_at']}\nSnapshot SHA-256 {sha}")
            if args.command in {"restore", "cleanup"}:
                bucket, prefix = _target(args.target, args.region)
                if (bucket, prefix, args.region) != (
                    data["bucket"],
                    data["prefix"],
                    data["region"],
                ):
                    raise SnapshotError(
                        "Target and region must exactly match the snapshot."
                    )
                if args.command == "cleanup":
                    _cleanup(data, args, sha)
                else:
                    _restore(bundle, data, args, sha)


def _backup(args: argparse.Namespace) -> None:
    bucket, prefix = _target(args.source, args.region)
    out = args.out
    if out.exists() or out.is_symlink():
        raise SnapshotError("Choose a new ZIP path. The destination already exists.")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        staged = Path(tmp) / "snapshot.zip"
        staged.touch(mode=0o600)
        with zipfile.ZipFile(staged, "w") as bundle:
            _capture(bundle, args.region, bucket, prefix)
        _inspect(staged, args)
        os.link(staged, out)  # Atomic, never overwrite even if the name just appeared.
    print(f"Wrote {out}. Keep this file private and record its SHA-256 separately.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup", help="Read S3 and write a new private ZIP.")
    backup.add_argument("source", metavar="s3://bucket[/prefix]")
    backup.add_argument("--region", required=True)
    backup.add_argument("--out", type=Path, required=True)
    verify = commands.add_parser("verify", help="Check all local bytes offline.")
    verify.add_argument("snapshot", type=Path)
    restore = commands.add_parser(
        "restore", allow_abbrev=False, help="Dry run unless confirmed."
    )
    cleanup = commands.add_parser(
        "cleanup",
        allow_abbrev=False,
        help="Withdraw unchanged release-only keys after restore.",
    )
    cleanup.add_argument(
        "--release", required=True, type=Path, help="Full Download site ZIP"
    )
    for action in (restore, cleanup):
        action.add_argument("snapshot", type=Path)
        action.add_argument("--target", required=True, metavar="s3://bucket[/prefix]")
        action.add_argument("--region", required=True)
        action.add_argument(
            "--confirm", metavar="SHA256", help="Apply the digest shown by the dry run."
        )
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            _backup(args)
        else:
            _inspect(args.snapshot, args)
    except SnapshotError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        # Keep SDK responses, authorization headers and signed URLs out of logs.
        message = "Check the snapshot and file permissions."
        if args.command == "backup":
            message = "Check disk space, s3:ListBucket and s3:GetObject, then retry."
        elif args.command == "restore" and args.confirm:
            message = "Check the snapshot and s3:PutObject. Some keys may have changed."
        elif args.command == "cleanup" and args.confirm:
            message = (
                "Check both ZIPs, bucket versioning, permissions and concurrent changes. "
                "Some objects may already have been withdrawn."
            )
        parser.exit(1, f"{args.command} failed ({type(exc).__name__}). {message}\n")


if __name__ == "__main__":
    main()
