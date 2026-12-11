"""The stores media bytes are kept in, and which one an instance uses."""

from __future__ import annotations

import hashlib
import io
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

import media_samples
from mycelium import media_bytes, media_store
from mycelium.media_bytes import (
    BlobKey,
    Blobs,
    DirectoryBlobs,
    MemoryBlobs,
    S3Blobs,
    S3Object,
)

DATA = bytes(range(256)) * 4
KEY = BlobKey("med_000000000001", hashlib.sha256(DATA).hexdigest())


class _Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class _Bucket:
    """The S3 calls the store makes, answered from a dict."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.ranges: list[str | None] = []

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[Bucket, Key] = Body

    def get_object(self, *, Bucket: str, Key: str, **kwargs: str) -> S3Object:
        data = self.head_object(Bucket=Bucket, Key=Key)
        requested = kwargs.get("Range")
        self.ranges.append(requested)
        if requested is not None:
            first, _, last = requested.removeprefix("bytes=").partition("-")
            data = data[int(first) : int(last) + 1 if last else None]
        return {"Body": _Body(data)}

    def head_object(self, *, Bucket: str, Key: str) -> bytes:
        if (Bucket, Key) not in self.objects:
            raise _Missing
        return self.objects[Bucket, Key]

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)


class _Body(io.BytesIO):
    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]:
        return iter(lambda: self.read(chunk_size), b"")


def _stores(tmp_path: Path) -> list[Blobs]:
    return [
        MemoryBlobs(),
        DirectoryBlobs(tmp_path / "media"),
        S3Blobs(
            _Bucket(),
            bucket="workspace-kb",
            prefix="media",
            identity="s3://workspace-kb/media",
            client_error=_Missing,
        ),
    ]


@pytest.mark.parametrize("index", range(3))
def test_a_store_returns_what_was_put_whole_or_as_a_range(tmp_path, index):
    blobs = _stores(tmp_path)[index]

    assert blobs.open(KEY) is None and not blobs.exists(KEY)
    blobs.put(KEY, DATA)

    assert blobs.exists(KEY)
    assert media_bytes.read(blobs, KEY) == DATA
    assert b"".join(blobs.open(KEY, 100, 50) or ()) == DATA[100:150]
    assert b"".join(blobs.open(KEY, 1000) or ()) == DATA[1000:]


@pytest.mark.parametrize("index", range(3))
def test_removing_twice_is_not_an_error(tmp_path, index):
    blobs = _stores(tmp_path)[index]
    blobs.put(KEY, DATA)

    blobs.remove(KEY)
    blobs.remove(KEY)

    assert not blobs.exists(KEY)


def test_a_bucket_store_keeps_objects_under_its_prefix_and_asks_for_the_range():
    bucket = _Bucket()
    blobs = S3Blobs(
        bucket,
        bucket="workspace-kb",
        prefix="media",
        identity="s3://workspace-kb/media",
        client_error=_Missing,
    )

    blobs.put(KEY, DATA)
    b"".join(blobs.open(KEY, 100, 50) or ())

    assert list(bucket.objects) == [("workspace-kb", f"media/{KEY.path}")]
    assert bucket.ranges == ["bytes=100-149"]


@pytest.mark.parametrize(
    ("media_id", "sha256"),
    [("../etc", KEY.sha256), ("med_000000000001", "../x"), ("med_1", KEY.sha256)],
)
def test_a_key_is_a_media_id_and_a_content_hash(media_id, sha256):
    with pytest.raises(ValueError):
        BlobKey(media_id, sha256)


def test_bytes_stay_in_the_data_directory_unless_a_bucket_is_named(tmp_path):
    blobs = media_bytes.configured(tmp_path, {})

    blobs.put(KEY, DATA)

    assert (tmp_path / "media" / KEY.media_id / KEY.sha256).read_bytes() == DATA


def test_a_trailing_slash_on_the_endpoint_names_the_same_store(tmp_path, monkeypatch):
    monkeypatch.setattr(
        media_bytes, "_s3_client", lambda endpoint, region: (_Bucket(), _Missing)
    )
    address = {"MYCELIUM_MEDIA_STORE": "s3://workspace-kb/media"}
    endpoint = "https://storage.example.com"

    plain, slashed = (
        media_bytes.configured(
            tmp_path, {**address, "MYCELIUM_MEDIA_S3_ENDPOINT": written}
        )
        for written in (endpoint, endpoint + "/")
    )

    assert plain.identity == slashed.identity


@pytest.mark.parametrize("address", ["gs://workspace-kb/media", "s3://", "media"])
def test_an_address_that_is_not_a_bucket_is_refused(tmp_path, address):
    with pytest.raises(ValueError, match="s3://<bucket>/<prefix>"):
        media_bytes.configured(tmp_path, {media_bytes.STORE_VARIABLE: address})


def _media_db() -> sqlite3.Connection:
    conn = media_store.connect(":memory:")
    media_store.migrate(conn)
    return conn


def test_an_instance_keeps_the_byte_store_it_first_used(tmp_path):
    conn = _media_db()
    media_store.check_store(conn, DirectoryBlobs(tmp_path), record=True)

    media_store.check_store(conn, DirectoryBlobs(tmp_path), record=True)
    with pytest.raises(media_store.StoreMismatch, match="the data directory"):
        media_store.check_store(conn, MemoryBlobs(), record=True)


def _item(
    conn: sqlite3.Connection, media_id: str, data: bytes, sha256: str | None = None
) -> BlobKey:
    key = BlobKey(media_id, hashlib.sha256(data).hexdigest())
    at = "2026-08-01T00:00:00.000Z"
    conn.execute(
        "INSERT INTO media_items (id, content_type, byte_size, sha256, "
        "content_updated_at, origin, created_at, updated_at) "
        "VALUES (?, 'image/png', ?, ?, ?, 'uploaded', ?, ?)",
        (media_id, len(data), sha256 or key.sha256, at, at, at),
    )
    return key


def test_bytes_an_earlier_build_kept_in_the_database_are_moved_out():
    conn = _media_db()
    first = _item(conn, "med_000000000001", media_samples.png())
    second = _item(conn, "med_000000000002", media_samples.png(colour=9))
    media_samples.legacy_bytes_table(
        conn,
        {
            first.media_id: media_samples.png(),
            second.media_id: media_samples.png(colour=9),
        },
    )
    blobs = MemoryBlobs()

    assert media_store.move_legacy_bytes(conn, blobs) == 2
    assert media_store.move_legacy_bytes(conn, blobs) == 0

    assert blobs.held == {
        first: media_samples.png(),
        second: media_samples.png(colour=9),
    }
    assert conn.execute("SELECT COUNT(*) FROM media_blobs").fetchone()[0] == 0


def test_bytes_that_do_not_match_their_hash_stay_where_they_are(caplog):
    conn = _media_db()
    _item(conn, "med_000000000001", media_samples.png(), sha256="0" * 64)
    media_samples.legacy_bytes_table(conn, {"med_000000000001": media_samples.png()})
    blobs = MemoryBlobs()

    assert media_store.move_legacy_bytes(conn, blobs) == 0

    assert blobs.held == {}
    assert conn.execute("SELECT COUNT(*) FROM media_blobs").fetchone()[0] == 1
    assert "med_000000000001" in caplog.text


def test_a_database_without_the_earlier_table_has_nothing_to_copy():
    assert media_store.move_legacy_bytes(_media_db(), MemoryBlobs()) == 0
