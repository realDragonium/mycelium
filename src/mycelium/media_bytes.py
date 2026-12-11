"""Where media bytes are kept: outside the databases.

An item's bytes live under `<media id>/<sha256>`, so a key names one content
of one item. Writing the same key again writes the same bytes, and no two
items share a key, which lets a replacement or deletion remove what it
supersedes without counting references.

Two stores: a `media/` directory in the data directory, and an S3-compatible
bucket (AWS S3, Cloudflare R2, MinIO) chosen with `MYCELIUM_MEDIA_STORE`.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, TypedDict
from urllib.parse import urlsplit

STORE_VARIABLE = "MYCELIUM_MEDIA_STORE"
ENDPOINT_VARIABLE = "MYCELIUM_MEDIA_S3_ENDPOINT"
REGION_VARIABLE = "MYCELIUM_MEDIA_S3_REGION"
DIRECTORY = "media"
DIRECTORY_IDENTITY = "directory"

MEDIA_ID = re.compile(r"med_[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class BlobKey:
    media_id: str
    sha256: str

    def __post_init__(self) -> None:
        if not MEDIA_ID.fullmatch(self.media_id):
            raise ValueError(f"not a media id: {self.media_id!r}")
        if not _SHA256.fullmatch(self.sha256):
            raise ValueError(f"not a content hash: {self.sha256!r}")

    @property
    def path(self) -> str:
        return f"{self.media_id}/{self.sha256}"


class Blobs(Protocol):
    @property
    def identity(self) -> str:
        """Names this store, so an instance can tell it from another."""
        ...

    def put(self, key: BlobKey, data: bytes) -> None: ...

    def open(
        self, key: BlobKey, start: int = 0, length: int | None = None
    ) -> Iterator[bytes] | None:
        """`length` bytes from `start` (to the end when None), in chunks, or
        None when the store holds nothing under the key."""
        ...

    def exists(self, key: BlobKey) -> bool: ...

    def remove(self, key: BlobKey) -> None:
        """Removing a key the store does not hold is not an error."""
        ...


def read(blobs: Blobs, key: BlobKey) -> bytes | None:
    chunks = blobs.open(key)
    return None if chunks is None else b"".join(chunks)


class MemoryBlobs:
    """For tests."""

    identity = "memory"

    def __init__(self) -> None:
        self.held: dict[BlobKey, bytes] = {}

    def put(self, key: BlobKey, data: bytes) -> None:
        self.held[key] = data

    def open(
        self, key: BlobKey, start: int = 0, length: int | None = None
    ) -> Iterator[bytes] | None:
        data = self.held.get(key)
        if data is None:
            return None
        end = len(data) if length is None else start + length
        return iter((data[start:end],))

    def exists(self, key: BlobKey) -> bool:
        return key in self.held

    def remove(self, key: BlobKey) -> None:
        self.held.pop(key, None)


class DirectoryBlobs:
    identity = DIRECTORY_IDENTITY

    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, key: BlobKey) -> Path:
        return self._root / key.media_id / key.sha256

    def put(self, key: BlobKey, data: bytes) -> None:
        target = self._path(key)
        created = [
            folder for folder in (self._root, target.parent) if not folder.exists()
        ]
        target.parent.mkdir(parents=True, exist_ok=True)
        # Written beside the target and renamed, so a reader never sees half
        # a file, and synced before the row that names it is committed.
        handle, staged = tempfile.mkstemp(dir=target.parent, prefix=".put-")
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(staged, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(staged)
            raise
        # A new name lasts through a power loss only once the directory
        # that lists it is synced too.
        for folder in (target.parent, *(made.parent for made in created)):
            _sync_directory(folder)

    def open(
        self, key: BlobKey, start: int = 0, length: int | None = None
    ) -> Iterator[bytes] | None:
        try:
            source = self._path(key).open("rb")
        except FileNotFoundError:
            return None
        return _file_chunks(source, start, length)

    def exists(self, key: BlobKey) -> bool:
        return self._path(key).is_file()

    def remove(self, key: BlobKey) -> None:
        target = self._path(key)
        target.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            target.parent.rmdir()


def _sync_directory(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        # Some network and FUSE volumes cannot sync a directory.
        with contextlib.suppress(OSError):
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _file_chunks(source: BinaryIO, start: int, length: int | None) -> Iterator[bytes]:
    with source:
        source.seek(start)
        remaining = length
        while remaining is None or remaining > 0:
            chunk = source.read(_CHUNK if remaining is None else min(_CHUNK, remaining))
            if not chunk:
                return
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


class S3Body(Protocol):
    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]: ...

    def close(self) -> None: ...


class S3Object(TypedDict):
    Body: S3Body


class S3Client(Protocol):
    """The four calls this module makes, as boto3's S3 client spells them."""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> object: ...

    def get_object(self, *, Bucket: str, Key: str, **kwargs: str) -> S3Object: ...

    def head_object(self, *, Bucket: str, Key: str) -> object: ...

    def delete_object(self, *, Bucket: str, Key: str) -> object: ...


_MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})


class S3Blobs:
    def __init__(
        self,
        client: S3Client,
        *,
        bucket: str,
        prefix: str,
        identity: str,
        client_error: type[Exception],
    ) -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = prefix
        self._client_error = client_error
        self.identity = identity

    def _key(self, key: BlobKey) -> str:
        return f"{self._prefix}/{key.path}" if self._prefix else key.path

    def _missing(self, error: Exception) -> bool:
        response = getattr(error, "response", None)
        if not isinstance(response, dict):
            return False
        return str(response.get("Error", {}).get("Code")) in _MISSING_CODES

    def put(self, key: BlobKey, data: bytes) -> None:
        self._client.put_object(Bucket=self._bucket, Key=self._key(key), Body=data)

    def open(
        self, key: BlobKey, start: int = 0, length: int | None = None
    ) -> Iterator[bytes] | None:
        if length == 0:
            return iter(()) if self.exists(key) else None
        ranged: dict[str, str] = {}
        if start or length is not None:
            last = "" if length is None else str(start + length - 1)
            ranged["Range"] = f"bytes={start}-{last}"
        try:
            found = self._client.get_object(
                Bucket=self._bucket, Key=self._key(key), **ranged
            )
        except self._client_error as error:
            if self._missing(error):
                return None
            raise
        return _body_chunks(found["Body"])

    def exists(self, key: BlobKey) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=self._key(key))
        except self._client_error as error:
            if self._missing(error):
                return False
            raise
        return True

    def remove(self, key: BlobKey) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=self._key(key))


def _body_chunks(body: S3Body) -> Iterator[bytes]:
    try:
        yield from body.iter_chunks(_CHUNK)
    finally:
        body.close()


def configured(data_dir: Path, environ: Mapping[str, str] = os.environ) -> Blobs:
    """The store the environment selects for the instance in `data_dir`."""
    address = (environ.get(STORE_VARIABLE) or "").strip()
    if not address:
        return DirectoryBlobs(data_dir / DIRECTORY)
    parts = urlsplit(address)
    if parts.scheme != "s3" or not parts.netloc or parts.query or parts.fragment:
        raise ValueError(
            f"{STORE_VARIABLE} must be s3://<bucket>/<prefix>, or unset to keep "
            f"media bytes in the data directory; it is {address!r}."
        )
    bucket, prefix = parts.netloc, parts.path.strip("/")
    # Without the trailing slash, so writing the same endpoint either way
    # names the same store.
    endpoint = (environ.get(ENDPOINT_VARIABLE) or "").strip().rstrip("/") or None
    region = (environ.get(REGION_VARIABLE) or "").strip() or None
    client, client_error = _s3_client(endpoint, region)
    location = f"s3://{bucket}/{prefix}" if prefix else f"s3://{bucket}"
    return S3Blobs(
        client,
        bucket=bucket,
        prefix=prefix,
        identity=f"{location} at {endpoint}" if endpoint else location,
        client_error=client_error,
    )


def _s3_client(
    endpoint: str | None, region: str | None
) -> tuple[S3Client, type[Exception]]:
    try:
        boto3 = importlib.import_module("boto3")
        config = importlib.import_module("botocore.config").Config
        client_error: type[Exception] = importlib.import_module(
            "botocore.exceptions"
        ).ClientError
    except ModuleNotFoundError as error:
        raise ValueError(
            f"{STORE_VARIABLE} names a bucket, which needs the S3 client: "
            "install mycelium with the `s3` extra."
        ) from error
    options: dict[str, str | dict[str, str]] = {
        # Newer clients add checksums to every request by default, which
        # S3-compatible services have refused.
        "request_checksum_calculation": "when_required",
        "response_checksum_validation": "when_required",
    }
    if endpoint:
        # A bucket-named host only resolves on AWS.
        options["s3"] = {"addressing_style": "path"}
    client: S3Client = boto3.client(
        "s3", endpoint_url=endpoint, region_name=region, config=config(**options)
    )
    return client, client_error
