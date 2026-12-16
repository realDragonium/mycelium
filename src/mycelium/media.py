"""Screenshots and short recordings attached to statements and concepts.

A media item is its bytes (sniffed and stripped by `media_formats`), alt text
that says what it shows (also what an AI reads instead of the picture), a
caption, where it came from, and its own audience label. The label works as a
statement's does (`store.audience_labels.grants`): unlabelled media is for
internal audiences only, and only a curator labels it. Media is checked
against its own label wherever it leaves the server, never against the
statement it is attached to, so an internal screenshot on an external
statement stays internal.

An agent uploads in two steps: `create_upload` returns a single-use link, and
the bytes are posted to it outside the tool call, because a model cannot
carry megabytes of base64 through its context. Captured media (browser
automation, not built yet) enters through `create` with `origin="captured"`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import (
    audiences,
    drafts_store,
    locales,
    media_bytes,
    media_formats,
    media_store,
    product_settings,
    store,
    timestamps,
)
from .media_bytes import BlobKey
from .media_store import Origin, TargetKind

logger = logging.getLogger(__name__)

#: How a document places media: `![alt](media:med_…)`. The server resolves the
#: reference wherever the document leaves it.
REFERENCE = re.compile(r"media:(med_[0-9a-f]{12})")
IMAGE = re.compile(r"!\[([^\]\n]*)\]\(media:(med_[0-9a-f]{12})\)")
UPLOAD_TTL = timedelta(minutes=15)
UPLOAD_PATH = "/api/media/uploads/"

LibraryFilter = Literal["all", "unattached", "no_alt_text", "unlabelled", "old"]


class Details(BaseModel):
    """What a curator or agent says about a media item."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    locale: locales.MediaLocale | None = None
    alt_text: str = Field(default="", max_length=1000)
    caption: str = Field(default="", max_length=1000)
    source_url: str | None = Field(
        default=None, max_length=1000, pattern=r"^https?://\S+$"
    )
    #: The product version or commit the media was captured against.
    product_version: str | None = Field(default=None, max_length=100)
    #: When it was captured, as an ISO date or timestamp.
    captured_at: str | None = Field(
        default=None, max_length=40, pattern=r"^\d{4}-\d{2}-\d{2}"
    )


class Attachment(BaseModel):
    kind: TargetKind
    id: str


class MediaView(BaseModel):
    id: str
    locale: locales.MediaLocale | None
    variant_of: str | None
    other_locales: list[locales.MediaLocale | None]
    content_type: str
    byte_size: int
    content_version: int
    content_updated_at: str
    alt_text: str
    caption: str
    origin: Origin
    source_url: str | None
    product_version: str | None
    captured_at: str | None
    #: Audience ids granted; None while unlabelled (internal audiences only).
    audiences: list[str] | None
    labelled_by: str | None
    labelled_at: str | None
    #: Set when the content was replaced after it was labelled.
    content_changed_at: str | None
    attachments: list[Attachment]
    #: Why the item is old, empty when it is not.
    stale: list[str]
    url: str
    created_at: str
    created_by: str | None


class MissingVariant(BaseModel):
    description: str
    locale: str


class Offer(BaseModel):
    """Media a documentation run may place, as the writer is told about it."""

    id: str
    alt_text: str
    caption: str
    content_type: str
    attached_to: list[str]


def _conn() -> sqlite3.Connection:
    return media_store.connection()


def settings() -> product_settings.MediaSettings:
    return product_settings.get(product_settings.MediaSettings)


def content_url(media_id: str) -> str:
    return f"/api/media/{media_id}/content"


# --- reading ------------------------------------------------------------------


def visible_to(row: sqlite3.Row, audience: audiences.Audience | None) -> bool:
    """Whether the audience may see the item; None is full access by role."""
    return audience is None or store.audience_labels.grants(
        media_store.label(row), audience.sees, audience.internal
    )


def stale_reasons(
    row: sqlite3.Row, config: product_settings.MediaSettings, now: datetime
) -> list[str]:
    reasons: list[str] = []
    taken = row["captured_at"] or row["content_updated_at"]
    try:
        when = datetime.fromisoformat(str(taken).replace("Z", "+00:00"))
    except ValueError:
        when = None
    if when is not None:
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        if now - when > timedelta(days=config.stale_after_days):
            reasons.append(f"older than {config.stale_after_days} days")
    version = row["product_version"]
    if config.product_version and version and version != config.product_version:
        reasons.append(
            f"captured against {version}; the product is at {config.product_version}"
        )
    return reasons


def _view(
    row: sqlite3.Row,
    attached: Sequence[tuple[TargetKind, str]],
    family: Sequence[str | None],
    config: product_settings.MediaSettings,
    now: datetime,
) -> MediaView:
    return MediaView(
        id=row["id"],
        locale=row["locale"],
        variant_of=row["variant_of"],
        other_locales=[tag for tag in family if tag != row["locale"]],
        content_type=row["content_type"],
        byte_size=row["byte_size"],
        content_version=row["content_version"],
        content_updated_at=row["content_updated_at"],
        alt_text=row["alt_text"],
        caption=row["caption"],
        origin=row["origin"],
        source_url=row["source_url"],
        product_version=row["product_version"],
        captured_at=row["captured_at"],
        audiences=media_store.label(row),
        labelled_by=row["labelled_by"],
        labelled_at=row["labelled_at"],
        content_changed_at=row["content_changed_at"],
        attachments=[Attachment(kind=kind, id=target) for kind, target in attached],
        stale=stale_reasons(row, config, now),
        url=content_url(row["id"]),
        created_at=row["created_at"],
        created_by=row["created_by"],
    )


def views(rows: Sequence[sqlite3.Row]) -> list[MediaView]:
    conn = _conn()
    attached = media_store.attachments(conn, [row["id"] for row in rows])
    config, now = settings(), datetime.now(UTC)
    families = media_store.family_locales(conn, (_root(row) for row in rows))
    return [
        _view(row, attached[row["id"]], families.get(_root(row), ()), config, now)
        for row in rows
    ]


def get(media_id: str) -> MediaView:
    return views([_require(media_id)])[0]


def _require(media_id: str) -> sqlite3.Row:
    row = media_store.get(_conn(), media_id)
    if row is None:
        raise ValueError(f"Media {media_id} does not exist.")
    return row


def for_target(kind: TargetKind, target_id: str) -> list[MediaView]:
    """The media attached to one statement or concept."""
    conn = _conn()
    ids = media_store.attached_to(conn, kind, [target_id]).get(target_id, [])
    rows = {row["id"]: row for row in media_store.get_many(conn, ids)}
    return views([rows[item] for item in ids if item in rows])


def library(show: LibraryFilter = "all", limit: int = 200) -> list[MediaView]:
    """Every media item, newest first, narrowed by `show`."""
    conn = _conn()
    where = {
        "all": "1",
        "unattached": "NOT EXISTS (SELECT 1 FROM media_attachments a "
        "WHERE a.media_id = coalesce(m.variant_of, m.id))",
        "no_alt_text": "m.alt_text = ''",
        "unlabelled": "m.audiences IS NULL",
        "old": "1",
    }[show]
    rows = list(
        conn.execute(
            f"SELECT * FROM media_items m WHERE {where} ORDER BY m.created_at DESC"
        )
    )
    if show == "old":
        config, now = settings(), datetime.now(UTC)
        rows = [row for row in rows if stale_reasons(row, config, now)]
    return views(rows[:limit])


class Counts(BaseModel):
    total: int
    old: int


def counts() -> Counts:
    rows = list(_conn().execute("SELECT * FROM media_items"))
    config, now = settings(), datetime.now(UTC)
    return Counts(
        total=len(rows), old=sum(1 for row in rows if stale_reasons(row, config, now))
    )


def find(media_id: str) -> sqlite3.Row:
    """The item, or `LookupError`."""
    row = media_store.get(_conn(), media_id)
    if row is None:
        raise LookupError(media_id)
    return row


def open_content(
    row: sqlite3.Row, start: int = 0, length: int | None = None
) -> Iterator[bytes]:
    """The item's bytes from `start`, in chunks. Raises `LookupError` when
    the byte store does not hold them."""
    try:
        key = media_store.key(row)
    except ValueError:
        raise LookupError(row["id"]) from None
    chunks = media_store.blobs().open(key, start, length)
    if chunks is None:
        raise LookupError(row["id"])
    return chunks


def stored_bytes(row: sqlite3.Row) -> bytes | None:
    try:
        key = media_store.key(row)
    except ValueError:
        return None
    return media_bytes.read(media_store.blobs(), key)


# --- writing ------------------------------------------------------------------


def _clean(data: bytes) -> media_formats.Cleaned:
    cleaned = media_formats.clean(data)
    config = settings()
    cap = config.video_max_bytes if cleaned.is_video else config.image_max_bytes
    if len(data) > cap:
        raise media_formats.Rejected(
            f"The file is {len(data):,} bytes; "
            f"{'videos' if cleaned.is_video else 'images'} may be at most {cap:,}."
        )
    return cleaned


def max_bytes() -> int:
    config = settings()
    return max(config.image_max_bytes, config.video_max_bytes)


#: Held while an item's content is created, replaced or deleted, across the
#: write to the byte store, the row's commit and the removal of superseded
#: bytes. Replacing A with B while another request replaces B with A could
#: otherwise remove bytes a committed row names.
_content_lock = threading.Lock()


def _remove_bytes(key: BlobKey) -> None:
    try:
        media_store.blobs().remove(key)
    except Exception:
        logger.exception("could not remove the bytes of media %s", key.media_id)


def _root(row: sqlite3.Row) -> str:
    return str(row["variant_of"] or row["id"])


def _check_locale(
    conn: sqlite3.Connection, root: str, locale: str | None, media_id: str
) -> None:
    if locale is None and media_id != root:
        raise ValueError("Choose a locale or mark this variant as language-neutral.")
    if conn.execute(
        "SELECT 1 FROM media_items WHERE coalesce(variant_of, id) = ? AND locale IS ? AND id != ?",
        (root, locale, media_id),
    ).fetchone():
        raise ValueError(
            f"This media already has a {locale} variant. Replace its file instead."
        )


def create(
    data: bytes,
    details: Details,
    *,
    origin: Origin,
    actor: str | None,
    attach: Sequence[tuple[TargetKind, str]] = (),
    variant_of: str | None = None,
    claim: Callable[[sqlite3.Connection], None] | None = None,
) -> MediaView:
    """`claim` runs inside the transaction that writes the item and may
    refuse it by raising."""
    if variant_of is not None and attach:
        raise ValueError("A variant shares the original item’s attachments.")
    cleaned = _clean(data)
    for kind, target in attach:
        _require_target(kind, target)
    media_id = "med_" + uuid.uuid4().hex[:12]
    key = BlobKey(media_id, hashlib.sha256(cleaned.data).hexdigest())
    now = timestamps.now()
    conn = _conn()
    with _content_lock:
        media_store.blobs().put(key, cleaned.data)
        try:
            with store.transaction(conn):
                if claim is not None:
                    claim(conn)
                if variant_of is not None:
                    variant_of = _root(_require(variant_of))
                    _check_locale(conn, variant_of, details.locale, media_id)
                conn.execute(
                    "INSERT INTO media_items (id, content_type, byte_size, sha256, "
                    "content_updated_at, alt_text, caption, origin, source_url, "
                    "product_version, captured_at, created_at, created_by, "
                    "updated_at, updated_by, locale, variant_of) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        media_id,
                        cleaned.content_type,
                        len(cleaned.data),
                        key.sha256,
                        now,
                        details.alt_text,
                        details.caption,
                        origin,
                        details.source_url,
                        details.product_version or None,
                        details.captured_at,
                        now,
                        actor,
                        now,
                        actor,
                        details.locale,
                        variant_of,
                    ),
                )
                for kind, target in attach:
                    _attach(conn, media_id, kind, target, actor, now)
        except BaseException:
            _remove_bytes(key)
            raise
    return get(media_id)


def replace_content(
    media_id: str,
    data: bytes,
    *,
    actor: str | None,
    claim: Callable[[sqlite3.Connection], None] | None = None,
) -> MediaView:
    """New bytes for the same item. Documents that place it become out of
    date, and a label decided before the change is flagged for confirming."""
    cleaned = _clean(data)
    conn = _conn()
    now = timestamps.now()
    with _content_lock:
        row = _require(media_id)
        old = _key_or_none(row)
        new = BlobKey(media_id, hashlib.sha256(cleaned.data).hexdigest())
        media_store.blobs().put(new, cleaned.data)
        try:
            with store.transaction(conn):
                if claim is not None:
                    claim(conn)
                conn.execute(
                    "UPDATE media_items SET content_type = ?, byte_size = ?, "
                    "sha256 = ?, content_version = content_version + 1, "
                    "content_updated_at = ?, content_changed_at = "
                    "CASE WHEN audiences IS NULL THEN NULL ELSE ? END, "
                    "updated_at = ?, updated_by = ? WHERE id = ?",
                    (
                        cleaned.content_type,
                        len(cleaned.data),
                        new.sha256,
                        now,
                        now,
                        now,
                        actor,
                        media_id,
                    ),
                )
        except BaseException:
            if new != old:
                _remove_bytes(new)
            raise
        if old is not None and old != new:
            _remove_bytes(old)
    return get(media_id)


def _key_or_none(row: sqlite3.Row) -> BlobKey | None:
    try:
        return media_store.key(row)
    except ValueError:
        return None


def update(media_id: str, details: Details, *, actor: str | None) -> MediaView:
    conn = _conn()
    with store.transaction(conn):
        row = _require(media_id)
        locale = (
            details.locale if "locale" in details.model_fields_set else row["locale"]
        )
        _check_locale(conn, _root(row), locale, media_id)
        conn.execute(
            "UPDATE media_items SET locale = ?, alt_text = ?, caption = ?, source_url = ?, "
            "product_version = ?, captured_at = ?, updated_at = ?, updated_by = ? "
            "WHERE id = ?",
            (
                locale,
                details.alt_text,
                details.caption,
                details.source_url,
                details.product_version or None,
                details.captured_at,
                timestamps.now(),
                actor,
                media_id,
            ),
        )
    return get(media_id)


def set_label(
    media_id: str, audience_ids: Sequence[str] | None, *, curator: str | None
) -> MediaView:
    """A curator's decision; None makes the item unlabelled again."""
    if audience_ids is not None:
        known = {item.id for item in audiences.live()}
        unknown = sorted(set(audience_ids) - known)
        if unknown:
            raise ValueError("Unknown audiences: " + ", ".join(unknown))
    conn = _conn()
    with store.transaction(conn):
        _require(media_id)
        conn.execute(
            "UPDATE media_items SET audiences = ?, labelled_by = ?, labelled_at = ?, "
            "content_changed_at = NULL WHERE id = ?",
            (
                None if audience_ids is None else json.dumps(sorted(set(audience_ids))),
                None if audience_ids is None else curator,
                None if audience_ids is None else timestamps.now(),
                media_id,
            ),
        )
    return get(media_id)


def confirm_label(media_id: str, *, curator: str | None) -> MediaView:
    """Keep the label after the content was replaced."""
    row = _require(media_id)
    return set_label(media_id, media_store.label(row), curator=curator)


def _require_target(kind: TargetKind, target_id: str) -> None:
    substrate = store.substrate_connection()
    found = (
        store.get_statement(substrate, target_id)
        if kind == "statement"
        else store.get_entity_by_id(substrate, target_id)
    )
    if found is None:
        noun = "Statement" if kind == "statement" else "Concept"
        raise ValueError(f"{noun} {target_id} does not exist.")


def _attach(
    conn: sqlite3.Connection,
    media_id: str,
    kind: TargetKind,
    target_id: str,
    actor: str | None,
    now: str,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO media_attachments "
        "(media_id, target_kind, target_id, attached_at, attached_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (media_id, kind, target_id, now, actor),
    )


def attach(
    media_id: str, kind: TargetKind, target_id: str, *, actor: str | None
) -> MediaView:
    _require_target(kind, target_id)
    conn = _conn()
    with store.transaction(conn):
        root = _root(_require(media_id))
        _attach(conn, root, kind, target_id, actor, timestamps.now())
    return get(media_id)


def detach(media_id: str, kind: TargetKind, target_id: str) -> MediaView:
    conn = _conn()
    with store.transaction(conn):
        root = _root(_require(media_id))
        conn.execute(
            "DELETE FROM media_attachments WHERE media_id = ? AND target_kind = ? "
            "AND target_id = ?",
            (root, kind, target_id),
        )
    return get(media_id)


def delete(media_id: str) -> None:
    conn = _conn()
    with _content_lock:
        with store.transaction(conn):
            key = _key_or_none(_require(media_id))
            # The oldest surviving variant becomes the attachment owner.
            successor = conn.execute(
                "SELECT id FROM media_items WHERE variant_of = ? ORDER BY created_at, id LIMIT 1",
                (media_id,),
            ).fetchone()
            if successor:
                conn.execute(
                    "UPDATE media_items SET variant_of = NULL WHERE id = ?",
                    (successor["id"],),
                )
                conn.execute(
                    "UPDATE media_items SET variant_of = ? WHERE variant_of = ?",
                    (successor["id"], media_id),
                )
                conn.execute(
                    "UPDATE media_attachments SET media_id = ? WHERE media_id = ?",
                    (successor["id"], media_id),
                )
            conn.execute("DELETE FROM media_items WHERE id = ?", (media_id,))
        if key is not None:
            _remove_bytes(key)


def target_merged(kind: TargetKind, from_id: str, into_id: str) -> None:
    if not media_store.is_configured():
        return
    conn = _conn()
    with store.transaction(conn):
        media_store.move_attachments(conn, kind, from_id, into_id)


def target_deleted(kind: TargetKind, target_id: str) -> None:
    if not media_store.is_configured():
        return
    conn = _conn()
    with store.transaction(conn):
        media_store.clear_attachments(conn, kind, target_id)


# --- two-step upload ------------------------------------------------------------


class Upload(BaseModel):
    upload_url: str
    expires_at: str
    max_bytes: int
    how: str


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class _UploadIntent(Details):
    variant_of: str | None = None
    #: The item whose content the upload replaces; None creates one.
    replaces: str | None = None


def create_upload(
    details: Details,
    *,
    actor: str | None,
    base_url: str,
    replaces: str | None = None,
    variant_of: str | None = None,
) -> Upload:
    """A single-use link that turns the bytes posted to it into a media item
    with these details, or into new content for the item it `replaces`. The
    link is the credential, so it expires soon."""
    if replaces is not None:
        _require(replaces)
    elif not details.alt_text:
        raise ValueError("Say what the media shows in alt_text.")
    if variant_of is not None:
        _check_locale(_conn(), _root(_require(variant_of)), details.locale, "")
    token = secrets.token_urlsafe(32)
    created = datetime.now(UTC)
    expires = timestamps.of(created + UPLOAD_TTL)
    conn = _conn()
    with store.transaction(conn):
        conn.execute(
            "DELETE FROM media_uploads WHERE expires_at < ?", (timestamps.of(created),)
        )
        conn.execute(
            "INSERT INTO media_uploads (token_hash, metadata_json, created_by, "
            "created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (
                _token_hash(token),
                _UploadIntent(
                    **details.model_dump(), replaces=replaces, variant_of=variant_of
                ).model_dump_json(),
                actor,
                timestamps.of(created),
                expires,
            ),
        )
    url = base_url.rstrip("/") + UPLOAD_PATH + token
    return Upload(
        upload_url=url,
        expires_at=expires,
        max_bytes=max_bytes(),
        how=(
            f"POST the file's bytes as the request body, for example "
            f"`curl --fail --data-binary @screenshot.png {url}`, within 15 "
            "minutes. "
            + (
                f"They become the new content of {replaces}."
                if replaces is not None
                else "The response holds the media id; cite it in "
                "set_operation_evidence as evidence of kind 'media'."
            )
        ),
    )


def complete_upload(token: str, data: bytes) -> MediaView:
    """Turn posted bytes into the item. The link stays usable until bytes it
    accepts arrive, so a refused file can be fixed and posted again."""
    conn = _conn()
    token_hash = _token_hash(token)
    unknown = "This upload link is unknown, used or expired."
    row = conn.execute(
        "SELECT * FROM media_uploads WHERE token_hash = ? AND expires_at >= ?",
        (token_hash, timestamps.now()),
    ).fetchone()
    if row is None:
        raise LookupError(unknown)
    intent = _UploadIntent.model_validate_json(row["metadata_json"])

    def use_link(writing: sqlite3.Connection) -> None:
        used = writing.execute(
            "DELETE FROM media_uploads WHERE token_hash = ? AND expires_at >= ?",
            (token_hash, timestamps.now()),
        )
        if used.rowcount == 0:
            raise LookupError(unknown)

    if intent.replaces is not None:
        return replace_content(
            intent.replaces, data, actor=row["created_by"], claim=use_link
        )
    return create(
        data,
        Details(**intent.model_dump(exclude={"replaces", "variant_of"})),
        variant_of=intent.variant_of,
        origin="agent",
        actor=row["created_by"],
        claim=use_link,
    )


# --- documentation ------------------------------------------------------------------


def offers(
    statement_ids: Iterable[str],
    entity_ids: Iterable[str],
    audience: audiences.Audience | None,
    locale: str | None = None,
) -> list[Offer | MissingVariant]:
    """Choose one visible file per attachment family, or request a translation."""
    if not media_store.is_configured():
        return []
    conn = _conn()
    targets: dict[str, list[str]] = {}
    wanted: tuple[tuple[TargetKind, Iterable[str]], ...] = (
        ("statement", statement_ids),
        ("entity", entity_ids),
    )
    for kind, ids in wanted:
        for target, media_ids in media_store.attached_to(
            conn, kind, sorted(set(ids))
        ).items():
            for media_id in media_ids:
                targets.setdefault(media_id, []).append(target)
    families: dict[str, dict[str | None, sqlite3.Row]] = {}
    for row in media_store.get_many(conn, targets):
        if row["alt_text"] and visible_to(row, audience):
            families.setdefault(_root(row), {})[row["locale"]] = row

    result: list[Offer | MissingVariant] = []
    preferred = locales.preferences(locale) if locale else []
    for variants in families.values():
        if locale is None:
            selected = next(
                (r for r in variants.values() if r["variant_of"] is None),
                variants.get("neutral"),
            )
        else:
            selected = next(
                (variants[tag] for tag in preferred if tag in variants),
                None,
            )
            if selected is None:
                source = next(iter(variants.values()))
                result.append(
                    MissingVariant(description=source["alt_text"], locale=locale)
                )
        if selected is not None:
            result.append(_offer(selected, targets[selected["id"]]))
    return result


def matches_locale(row: sqlite3.Row, locale: str | None) -> bool:
    return locale is None or row["locale"] in locales.preferences(locale)


def placeable(
    media_ids: Iterable[str],
    audience: audiences.Audience | None,
    locale: str | None = None,
) -> dict[str, Offer]:
    """Recheck the files already offered to a resuming documentation task."""
    if not media_store.is_configured():
        return {}
    conn = _conn()
    rows = media_store.get_many(conn, media_ids)
    attached = media_store.attachments(conn, [row["id"] for row in rows])
    return {
        row["id"]: _offer(row, [target for _kind, target in attached[row["id"]]])
        for row in rows
        if row["alt_text"] and visible_to(row, audience) and matches_locale(row, locale)
    }


def _offer(row: sqlite3.Row, attached_to: list[str]) -> Offer:
    return Offer(
        id=row["id"],
        alt_text=row["alt_text"],
        caption=row["caption"],
        content_type=row["content_type"],
        attached_to=attached_to,
    )


def published_files(
    body: str, audience: tuple[str, bool] | None, locale: str | None = None
) -> list[tuple[sqlite3.Row, bytes]]:
    """The media a body places, with its bytes, for publishing beside it.
    Raises `ValueError` naming what is missing or what `audience`, as
    (id, internal), may not see: publishing never carries such media out."""
    wanted = referenced(body)
    if not wanted:
        return []
    conn = _conn()
    rows = {row["id"]: row for row in media_store.get_many(conn, wanted)}
    missing = [item for item in wanted if item not in rows]
    if missing:
        raise ValueError(
            f"The document places media that no longer exists: {', '.join(missing)}. "
            "Revise it before publishing."
        )

    def visible(row: sqlite3.Row) -> bool:
        return audience is None or store.audience_labels.grants(
            media_store.label(row), audiences.sees_of(audience[0]), audience[1]
        )

    hidden = [item for item in wanted if not visible(rows[item])]
    if hidden:
        raise ValueError(
            "The document places media its audience may not see: "
            f"{', '.join(hidden)}. Label it for that audience or revise the "
            "document before publishing."
        )
    files: list[tuple[sqlite3.Row, bytes]] = []
    for media_id in wanted:
        row = rows[media_id]
        data = stored_bytes(row)
        if data is None:
            # Replaced since the rows were read, which removed those bytes.
            # Its label may have changed with it.
            current = media_store.get(conn, media_id)
            if current is not None and visible(current):
                row, data = current, stored_bytes(current)
        if data is None:
            raise ValueError(f"The bytes of media {media_id} are missing.")
        if not matches_locale(row, locale):
            raise ValueError(
                f"Media {media_id} does not match the profile locale {locale}. Revise the document before publishing."
            )
        files.append((row, data))
    return files


def is_recording(content_type: str) -> bool:
    return media_formats.EXTENSIONS.get(content_type) in media_formats.VIDEO


def recordings(body: str) -> set[str]:
    """The media a document body places that are recordings."""
    wanted = referenced(body)
    if not wanted or not media_store.is_configured():
        return set()
    return {
        str(row["id"])
        for row in media_store.get_many(_conn(), wanted)
        if is_recording(str(row["content_type"]))
    }


def referenced(body: str) -> list[str]:
    """Media ids a document body places, in order of first appearance."""
    return list(dict.fromkeys(REFERENCE.findall(body)))


# --- drafts -------------------------------------------------------------------------


def describe_evidence(
    items: list[drafts_store.Evidence],
) -> list[drafts_store.Evidence]:
    """Check that media evidence names real media, and give the reviewer its
    alt text and caption when the producer quoted nothing."""
    described: list[drafts_store.Evidence] = []
    for item in items:
        if item.media_id is not None:
            row = _require(item.media_id)
            if not item.excerpt:
                excerpt = f"Alt text: {row['alt_text']}"
                if row["caption"]:
                    excerpt += f"\nCaption: {row['caption']}"
                item = item.model_copy(update={"excerpt": excerpt[:1500]})
        described.append(item)
    return described


def _written(result: object) -> list[tuple[TargetKind, str]]:
    """The statements and concepts a replayed operation wrote."""
    if not isinstance(result, dict):
        return []
    if isinstance(result.get("statement_id"), str):
        return [("statement", result["statement_id"])]
    if isinstance(result.get("entity_id"), str):
        return [("entity", result["entity_id"])]
    items = result.get("results")
    if isinstance(items, list):
        return [
            ("statement", item["statement_id"])
            for item in items
            if isinstance(item, dict) and isinstance(item.get("statement_id"), str)
        ]
    return []


def attach_applied(
    ops: Sequence[sqlite3.Row],
    results: Sequence[Mapping[str, object]],
    *,
    actor: str | None,
) -> int:
    """Attach each operation's media evidence to what the operation wrote,
    once the draft's substrate writes have committed. Idempotent, so a
    recovered application can run it again."""
    by_seq = {item.get("seq"): item.get("result") for item in results}
    pending: list[tuple[str, TargetKind, str]] = []
    for op in ops:
        if not op["evidence_json"]:
            continue
        evidence = json.loads(op["evidence_json"])
        media_ids = [
            str(item["media_id"])
            for item in evidence
            if isinstance(item, dict) and item.get("media_id")
        ]
        for kind, target in _written(by_seq.get(op["seq"])):
            pending.extend((media_id, kind, target) for media_id in media_ids)
    if not pending or not media_store.is_configured():
        return 0
    conn = _conn()
    now = timestamps.now()
    with store.transaction(conn):
        existing = {
            row["id"]: _root(row)
            for row in media_store.get_many(conn, (p[0] for p in pending))
        }
        for media_id, kind, target in pending:
            if media_id in existing:
                _attach(conn, existing[media_id], kind, target, actor, now)
    return sum(1 for item in pending if item[0] in existing)
