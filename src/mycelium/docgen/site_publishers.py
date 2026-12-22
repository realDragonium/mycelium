"""Publish one static site into a dedicated S3 or S3-compatible prefix.

Publishing replaces objects in place. Upload dependencies before the pages
that name them, keep fingerprinted assets for older pages, and only remove
keys recorded for this same target. A failed publish can be retried.
"""

from __future__ import annotations

import importlib
import mimetypes
import os
import re
import threading
import uuid
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import groupby
from typing import Protocol
from urllib.parse import quote, urlsplit

from .. import quarantine

PublishProgress = Callable[[str, int, int, int, int], None]


class PublisherError(ValueError):
    """A safe message and the site-relative writes acknowledged by storage."""

    def __init__(
        self,
        message: str,
        *,
        uploaded: Collection[str] = (),
        deleted: Collection[str] = (),
    ) -> None:
        super().__init__(message)
        self.uploaded: frozenset[str] = frozenset(uploaded)
        self.deleted: frozenset[str] = frozenset(deleted)


@dataclass(frozen=True)
class S3Target:
    bucket: str
    region: str
    prefix: str = ""
    distribution_id: str = ""
    endpoint: str = field(default="", repr=False)
    access_key_env: str = field(default="", repr=False)
    secret_key_env: str = field(default="", repr=False)

    @property
    def key_prefix(self) -> str:
        return self.prefix + "/" if self.prefix else ""


class _Bucket(Protocol):
    def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> object: ...

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, CacheControl: str
    ) -> object: ...

    def delete_object(self, *, Bucket: str, Key: str) -> object: ...


class _CloudFront(Protocol):
    def create_invalidation(
        self, *, DistributionId: str, InvalidationBatch: Mapping[str, object]
    ) -> object: ...


def safe_path(path: str) -> bool:
    """A relative file name without hidden, empty, or URL-encoded components."""
    return all(
        re.fullmatch(r"[\w-][\w .-]*", part) and not part.endswith((".", " "))
        for part in path.split("/")
    )


def _valid_endpoint(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
        return (
            parts.scheme == "https"
            and bool(parts.hostname)
            and parts.username is None
            and parts.port != 0
            and parts.path in ("", "/")
            and not re.search(r"[?#%\\\s\x00-\x1f]", endpoint)
        )
    except ValueError:
        return False


def validate_target(target: S3Target) -> None:
    """Validate saved coordinates without loading credentials or contacting a provider."""
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", target.bucket)
        or ".." in target.bucket
        or re.fullmatch(r"(?:[0-9]+\.){3}[0-9]+", target.bucket)
    ):
        raise PublisherError("Check the S3 bucket name.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", target.region):
        raise PublisherError("Check the S3 region.")
    if target.prefix and (
        not safe_path(target.prefix) or len(target.key_prefix.encode()) >= 1024
    ):
        raise PublisherError("Use a relative S3 prefix without a trailing slash.")
    if target.distribution_id and not re.fullmatch(
        r"[A-Z0-9]+", target.distribution_id
    ):
        raise PublisherError("Check the CloudFront distribution ID.")
    names = (target.access_key_env, target.secret_key_env)
    if target.endpoint:
        if not _valid_endpoint(target.endpoint):
            raise PublisherError(
                "Use an HTTPS storage endpoint without credentials or a path."
            )
        if target.distribution_id:
            raise PublisherError(
                "CloudFront cache refresh requires an AWS destination."
            )
        if names[0] == names[1] or not all(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in names
        ):
            raise PublisherError(
                "Configure separate access and secret key variables for this endpoint."
            )
    elif any(names):
        raise PublisherError("An AWS destination uses the server's AWS credentials.")


def validate_paths(target: S3Target, paths: Collection[str]) -> None:
    validate_target(target)
    for path in paths:
        if not safe_path(path) or len((target.key_prefix + path).encode()) > 1024:
            raise PublisherError(
                "Check site paths. S3 keys must be safe and at most 1024 bytes."
            )


def _credentials(target: S3Target) -> dict[str, str]:
    if not target.endpoint:
        return {}
    access_key = os.environ.get(target.access_key_env)
    secret_key = os.environ.get(target.secret_key_env)
    if not access_key or not secret_key:
        raise PublisherError(
            "The server is missing credentials for this S3-compatible endpoint."
        )
    return {"aws_access_key_id": access_key, "aws_secret_access_key": secret_key}


def _clients(
    target: S3Target, *, invalidate: bool
) -> tuple[_Bucket, _CloudFront | None]:
    if quarantine.active():
        raise PublisherError("Site publishing is disabled while in quarantine.")
    credentials = _credentials(target)
    try:
        # Optional dependency, as for the private media store.
        boto3 = importlib.import_module("boto3")
        config = importlib.import_module("botocore.config").Config
        session = boto3.Session()
        options: dict[str, object] = {
            "ignore_configured_endpoint_urls": True,
            "connect_timeout": 5,
            "retries": {"mode": "standard", "total_max_attempts": 3},
        }
        if target.endpoint:
            # Compatible services may lack bucket-named hosts or reject
            # optional checksums added by newer versions of the AWS SDK.
            options.update(
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            )
        bucket = session.client(
            "s3",
            region_name=target.region,
            endpoint_url=target.endpoint or None,
            config=config(**options),
            **credentials,
        )
        cloudfront = (
            session.client("cloudfront", config=config(**options))
            if invalidate and target.distribution_id
            else None
        )
        return bucket, cloudfront
    except ModuleNotFoundError:
        raise PublisherError(
            "Install Mycelium with the s3 extra to publish sites."
        ) from None
    except Exception:
        raise PublisherError(
            "Cannot initialize the publisher. Check the server's credentials and region."
        ) from None


def check(target: S3Target) -> str:
    """Exercise the publisher's scoped read access without changing any object."""
    validate_target(target)
    bucket, _ = _clients(target, invalidate=False)
    try:
        bucket.list_objects_v2(
            Bucket=target.bucket, Prefix=target.key_prefix, MaxKeys=1
        )
    except Exception:
        raise PublisherError(
            "Cannot list the site prefix. Check the bucket, region, endpoint and "
            "s3:ListBucket permission for this prefix."
        ) from None
    return (
        "Can list the site prefix. Write, delete and cache permissions were not tested."
    )


def retained(path: str) -> bool:
    """Keep immutable dependencies for readers still viewing an older release."""
    return path.startswith("_astro/") or bool(
        re.fullmatch(r"media/[0-9a-f]{64}\.[a-z0-9]+", path)
    )


def _phase(path: str) -> int:
    if retained(path):
        return 0
    if not path.lower().endswith((".html", ".htm")):
        return 1
    return 3 if path == "index.html" else 2


def cache_paths(
    target: S3Target,
    *,
    reset: bool,
    selective: bool,
    added: list[str],
    changed: list[str],
    removed: list[str],
) -> list[str]:
    """Cover both viewer and rewritten paths for a directory-index site."""
    if not target.distribution_id:
        return []
    if reset:
        return ["/*"]
    paths = changed + removed + [p for p in added if not retained(p)]
    if not paths:
        return []
    # Custom rewrites and cached errors may be served at arbitrary URLs.
    if not selective or "404.html" in paths:
        return ["/*"]
    urls: set[str] = set()
    for path in paths:
        url = "/" + quote(path)
        urls.add(url)
        if url.endswith("/index.html"):
            directory = url.removesuffix("index.html")
            urls.add(directory)
            urls.add(directory.rstrip("/") or "/")
        # Bound invalidation charges for a large release.
        if len(urls) > 100:
            return ["/*"]
    return sorted(urls)


def publish(
    target: S3Target,
    files: Mapping[str, bytes],
    *,
    previous: Collection[str] = (),
    unchanged: Collection[str] = (),
    invalidations: Collection[str] = ("/*",),
    progress: PublishProgress | None = None,
) -> None:
    """Apply the reviewed changes to a complete, nonempty release.

    `previous` names only paths this site managed at this exact destination.
    Keep the entire desired file set in the deletion comparison, including
    files whose bytes need no upload.
    Progress counts acknowledged writes and their bytes against the planned
    upload. Calls are serialized and may come from an upload thread.
    A successful return does not imply that every edge cache has refreshed.
    """
    if not files:
        raise PublisherError("Cannot publish an empty site.")
    validate_paths(target, set(files).union(previous))
    reused = set(unchanged)
    if not reused <= files.keys() & set(previous):
        raise PublisherError("Cannot reuse files outside the previous release.")
    writes = files.keys() - reused
    removals = {p for p in set(previous).difference(files) if not retained(p)}
    refresh = bool(invalidations and target.distribution_id)
    if not writes and not removals and not refresh:
        return
    bucket, cloudfront = _clients(target, invalidate=refresh)
    uploaded: set[str] = set()
    upload_lock = threading.Lock()
    deleted: set[str] = set()
    # Keep references to the selected bodies so even a lazy mapping is read
    # just once. Reused assets are absent from both transfer totals.
    bodies = {p: files[p] for p in writes} if progress is not None else files
    upload_bytes = sum(map(len, bodies.values())) if progress is not None else 0
    transferred = 0

    def report(stage: str, written: int = 0) -> None:
        nonlocal transferred
        if progress is not None:
            transferred += written
            progress(stage, len(uploaded), len(writes), transferred, upload_bytes)

    def upload(path: str) -> None:
        body = bodies[path]
        bucket.put_object(
            Bucket=target.bucket,
            Key=target.key_prefix + path,
            Body=body,
            ContentType=mimetypes.guess_type(path)[0] or "application/octet-stream",
            CacheControl=(
                "public, max-age=31536000, immutable"
                if retained(path)
                else "public, max-age=300"
            ),
        )
        with upload_lock:
            uploaded.add(path)
            report("Uploading website files", len(body))

    if writes:
        report("Uploading website files")
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _, paths in groupby(sorted(writes, key=_phase), key=_phase):
                # Wait for the whole phase, propagating any upload failure.
                list(pool.map(upload, paths))
    except Exception:
        # The pool has joined all workers, including writes that finished
        # after a sibling failed. Capture their results before returning.
        raise PublisherError(
            "Site upload failed. Some files may have changed. Check s3:PutObject and retry.",
            uploaded=uploaded,
        ) from None
    if removals:
        report(f"Deleting obsolete files (0 of {len(removals)})")
    try:
        for path in sorted(removals):
            bucket.delete_object(Bucket=target.bucket, Key=target.key_prefix + path)
            deleted.add(path)
            report(f"Deleting obsolete files ({len(deleted)} of {len(removals)})")
    except Exception:
        raise PublisherError(
            "Site uploaded, but old files remain. Check s3:DeleteObject and retry.",
            uploaded=uploaded,
            deleted=deleted,
        ) from None
    if cloudfront is not None:
        report("Requesting cache refresh")
        try:
            cloudfront.create_invalidation(
                DistributionId=target.distribution_id,
                InvalidationBatch={
                    "CallerReference": uuid.uuid4().hex,
                    "Paths": {
                        "Quantity": len(invalidations),
                        "Items": list(invalidations),
                    },
                },
            )
        except Exception:
            raise PublisherError(
                "Site uploaded, but cache refresh failed. Check the distribution "
                "and cloudfront:CreateInvalidation permission and retry.",
                uploaded=uploaded,
                deleted=deleted,
            ) from None
