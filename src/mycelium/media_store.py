"""Media items, their bytes and what they are attached to.

Its own SQLite file (`mycelium-media.db`), so the substrate stays small and a
backup can leave media out. Attachments name statements and concepts by id,
as anchors in the drafts database do; the server moves or clears them when a
statement or concept is merged or deleted.

The bytes are not here: they are in the instance's byte store
(`media_bytes`), and this database records which store that is. Builds that
kept the bytes in a `media_blobs` table leave it behind; `move_legacy_bytes`
empties it into the byte store at startup.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Literal

from . import media_bytes
from .connections import ConnectionProvider
from .media_bytes import BlobKey, Blobs

logger = logging.getLogger(__name__)

DB_NAME = "mycelium-media.db"

Origin = Literal["uploaded", "agent", "captured"]
TargetKind = Literal["statement", "entity"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_items (
    id                  TEXT PRIMARY KEY,
    content_type        TEXT NOT NULL,
    byte_size           INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    content_version     INTEGER NOT NULL DEFAULT 1,
    content_updated_at  TEXT NOT NULL,
    alt_text            TEXT NOT NULL DEFAULT '',
    caption             TEXT NOT NULL DEFAULT '',
    origin              TEXT NOT NULL CHECK (origin IN ('uploaded', 'agent', 'captured')),
    source_url          TEXT,
    product_version     TEXT,
    captured_at         TEXT,
    audiences           TEXT,
    labelled_by         TEXT,
    labelled_at         TEXT,
    content_changed_at  TEXT,
    created_at          TEXT NOT NULL,
    created_by          TEXT,
    updated_at          TEXT NOT NULL,
    updated_by          TEXT,
    locale              TEXT,
    variant_of          TEXT REFERENCES media_items(id) DEFERRABLE INITIALLY DEFERRED
);
-- Where builds before the byte store kept the bytes. Nothing is written
-- here, and startup empties it into the byte store.
CREATE TABLE IF NOT EXISTS media_blobs (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    data     BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS media_attachments (
    media_id    TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('statement', 'entity')),
    target_id   TEXT NOT NULL,
    attached_at TEXT NOT NULL,
    attached_by TEXT,
    PRIMARY KEY (media_id, target_kind, target_id)
);
CREATE INDEX IF NOT EXISTS media_attachments_target
    ON media_attachments (target_kind, target_id);
CREATE TABLE IF NOT EXISTS media_uploads (
    token_hash    TEXT PRIMARY KEY,
    metadata_json TEXT NOT NULL,
    created_by    TEXT,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_byte_store (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    identity TEXT NOT NULL
);
"""

_LEGACY_BYTES = "media_blobs"


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


_provider: ConnectionProvider[str] = ConnectionProvider("media", connect)


def configure(db_path: Path | str) -> None:
    _provider.configure(str(db_path))


def connection() -> sqlite3.Connection:
    """The calling thread's media connection."""
    return _provider.connection()


def is_configured() -> bool:
    return _provider.is_configured()


def use_connection(conn: sqlite3.Connection) -> None:
    """Pin `conn` as this thread's media connection (for :memory: / tests)."""
    _provider.use(conn)


def reset() -> None:
    _provider.reset()
    use_blobs(None)


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(media_items)")}
    if "locale" not in columns:
        conn.execute("ALTER TABLE media_items ADD COLUMN locale TEXT")
    if "variant_of" not in columns:
        conn.execute(
            "ALTER TABLE media_items ADD COLUMN variant_of TEXT REFERENCES media_items(id) DEFERRABLE INITIALLY DEFERRED"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS media_locales ON media_items "
        "(coalesce(variant_of, id), coalesce(locale, ''))"
    )
    conn.commit()


class StoreMismatch(RuntimeError):
    pass


_blobs: Blobs | None = None


def use_blobs(store: Blobs | None) -> None:
    global _blobs
    _blobs = store


def blobs() -> Blobs:
    if _blobs is None:
        raise RuntimeError("the media byte store is not configured")
    return _blobs


def recorded_store(conn: sqlite3.Connection) -> str | None:
    """The byte store this database's items were written to, if any was
    recorded. A database from before byte stores has no record."""
    if not _has_table(conn, "media_byte_store"):
        return None
    row = conn.execute("SELECT identity FROM media_byte_store").fetchone()
    return None if row is None else str(row["identity"])


def check_store(conn: sqlite3.Connection, store: Blobs, *, record: bool) -> None:
    """Refuse a byte store other than the one this instance's media is in.
    With `record`, an instance that has none yet takes this one."""
    recorded = recorded_store(conn)
    if recorded is None:
        if record:
            conn.execute(
                "INSERT INTO media_byte_store (id, identity) VALUES (1, ?)",
                (store.identity,),
            )
            conn.commit()
        return
    if recorded != store.identity:
        raise StoreMismatch(
            f"This instance keeps its media bytes in {_described(recorded)}, but "
            f"it is configured for {_described(store.identity)}. Set "
            f"{media_bytes.STORE_VARIABLE} (and {media_bytes.ENDPOINT_VARIABLE}) "
            "back, or move the instance with `mycelium export` and `import`."
        )


def _described(identity: str) -> str:
    if identity == media_bytes.DIRECTORY_IDENTITY:
        return "the data directory"
    return identity


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def key(row: sqlite3.Row) -> BlobKey:
    return BlobKey(str(row["id"]), str(row["sha256"]))


def move_legacy_bytes(conn: sqlite3.Connection, store: Blobs) -> int:
    """Move bytes an earlier build kept in this database to the byte store.
    Returns how many items were moved.

    An item whose bytes do not match its recorded hash is logged and left in
    the table: its content is not served."""
    if not _has_table(conn, _LEGACY_BYTES):
        return 0
    items = conn.execute(
        f"SELECT m.id, m.sha256 FROM media_items m JOIN {_LEGACY_BYTES} b "
        "ON b.media_id = m.id ORDER BY m.id"
    ).fetchall()
    moved = 0
    for item in items:
        (held,) = conn.execute(
            f"SELECT data FROM {_LEGACY_BYTES} WHERE media_id = ?", (item["id"],)
        ).fetchone()
        data = bytes(held)
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            logger.error(
                "media %s: the bytes in the database do not match the item's "
                "content hash; not moved to the byte store",
                item["id"],
            )
            continue
        try:
            blob = key(item)
        except ValueError:
            logger.error(
                "media %s: not a media id; its bytes are not moved", item["id"]
            )
            continue
        store.put(blob, data)
        # One item at a time, so an interrupted start loses nothing and the
        # next one carries on.
        conn.execute(f"DELETE FROM {_LEGACY_BYTES} WHERE media_id = ?", (item["id"],))
        conn.commit()
        moved += 1
    return moved


def get(conn: sqlite3.Connection, media_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM media_items WHERE id = ?", (media_id,)
    ).fetchone()
    return row


def get_many(conn: sqlite3.Connection, media_ids: Iterable[str]) -> list[sqlite3.Row]:
    wanted = sorted(set(media_ids))
    rows: list[sqlite3.Row] = []
    for offset in range(0, len(wanted), 500):
        chunk = wanted[offset : offset + 500]
        rows.extend(
            conn.execute(
                "SELECT * FROM media_items WHERE id IN "
                f"({', '.join('?' for _ in chunk)})",
                chunk,
            )
        )
    return rows


def label(row: sqlite3.Row) -> list[str] | None:
    """The audiences a curator granted, or None while unlabelled."""
    raw = row["audiences"]
    if raw is None:
        return None
    value = json.loads(raw)
    return [str(item) for item in value] if isinstance(value, list) else []


def family_locales(
    conn: sqlite3.Connection, roots: Iterable[str]
) -> dict[str, list[str | None]]:
    wanted = sorted(set(roots))
    found: dict[str, list[str | None]] = {}
    for offset in range(0, len(wanted), 500):
        chunk = wanted[offset : offset + 500]
        for row in conn.execute(
            "SELECT coalesce(variant_of, id) AS root, locale FROM media_items "
            f"WHERE coalesce(variant_of, id) IN ({', '.join('?' for _ in chunk)}) "
            "ORDER BY locale",
            chunk,
        ):
            found.setdefault(row["root"], []).append(row["locale"])
    return found


def attachments(
    conn: sqlite3.Connection, media_ids: Sequence[str]
) -> dict[str, list[tuple[TargetKind, str]]]:
    found: dict[str, list[tuple[TargetKind, str]]] = {item: [] for item in media_ids}
    for offset in range(0, len(media_ids), 500):
        chunk = list(media_ids[offset : offset + 500])
        for row in conn.execute(
            "SELECT m.id AS media_id, a.target_kind, a.target_id FROM media_items m "
            "JOIN media_attachments a ON a.media_id = coalesce(m.variant_of, m.id) "
            f"WHERE m.id IN ({', '.join('?' for _ in chunk)}) "
            "ORDER BY attached_at, target_id",
            chunk,
        ):
            found[str(row["media_id"])].append(
                (row["target_kind"], str(row["target_id"]))
            )
    return found


def attached_to(
    conn: sqlite3.Connection, kind: TargetKind, target_ids: Sequence[str]
) -> dict[str, list[str]]:
    """Media ids attached to each target, oldest attachment first."""
    found: dict[str, list[str]] = {}
    for offset in range(0, len(target_ids), 500):
        chunk = list(target_ids[offset : offset + 500])
        for row in conn.execute(
            "SELECT m.id AS media_id, a.target_id FROM media_attachments a "
            "JOIN media_items m ON a.media_id = coalesce(m.variant_of, m.id) "
            f"WHERE target_kind = ? AND target_id IN ({', '.join('?' for _ in chunk)}) "
            "ORDER BY attached_at, a.media_id, m.created_at, m.id",
            (kind, *chunk),
        ):
            found.setdefault(str(row["target_id"]), []).append(str(row["media_id"]))
    return found


def move_attachments(
    conn: sqlite3.Connection, kind: TargetKind, from_id: str, into_id: str
) -> int:
    """Re-point a merged-away target's attachments at the survivor."""
    moved = conn.execute(
        "INSERT OR IGNORE INTO media_attachments "
        "(media_id, target_kind, target_id, attached_at, attached_by) "
        "SELECT media_id, target_kind, ?, attached_at, attached_by "
        "FROM media_attachments WHERE target_kind = ? AND target_id = ?",
        (into_id, kind, from_id),
    ).rowcount
    clear_attachments(conn, kind, from_id)
    return moved


def clear_attachments(
    conn: sqlite3.Connection, kind: TargetKind, target_id: str
) -> int:
    return conn.execute(
        "DELETE FROM media_attachments WHERE target_kind = ? AND target_id = ?",
        (kind, target_id),
    ).rowcount
