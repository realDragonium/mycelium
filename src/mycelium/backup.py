"""Export / import an instance — substrate plus its steering texts — as a
portable .tar.gz archive.

The same code powers manual exports ("snapshot this for sharing") and
automated backups ("snapshot this on a schedule"). Future automated
destinations (S3, cron, etc.) wrap the same `export_substrate` function;
they don't reimplement serialization.

Each database is read as one consistent snapshot; different databases are read
one after another.

Archive layout
--------------
    manifest.json              metadata + row counts + flags
    data.jsonl                 relational data, one record per line,
                                discriminated by `_kind`, dependency-ordered
    history.jsonl              audit log events (omit with --no-history)
    auth.jsonl                 users, MCP tokens, invites, OAuth clients
    drafts.jsonl               drafts, their ops, reviews, applications, runs,
                               and the AI usage ledger
    prompts.jsonl              editable prompt texts, every version
    media.jsonl                media items and attachments (omit with --no-media)
    media/<id>/<sha256>        the bytes of each media item
    shipped-prompt-texts.jsonl when each shipped prompt default was first seen
    documentation.json         generated documents, revisions, runs and deliveries
    draft-review-settings.json saved review controls (when configured)
    model-settings.json        saved per-action models (when configured)
    product-settings.json      saved product controls (when configured)
    vectors/mycelium.vec       statement vector index (omit with --no-vectors)
    vectors/mycelium.vec.meta.json
    vectors/mycelium-names.vec
    vectors/mycelium-names.vec.meta.json

Records carry their full column set, including audit columns and the
internal autoincrement keys (link_id, node_id) so the substrate
round-trips byte-for-byte at the semantic level. Vector index files are
copied verbatim — they're binary blobs produced by hnswlib.

Every table in every instance database is either archived or listed in
`UNARCHIVED_TABLES` with the reason it may be lost; `test_backup_lossless`
enforces that, so a new table cannot silently fall out of backups. Token
hashes and invite links make an archive as sensitive as the data directory
itself.

Prompt texts live in their own DB (`mycelium-prompts.db`) and are instance
configuration, not substrate — but nothing outside the instance can
reconstruct an operator's edit, so they ride along in every archive with no
opt-out flag. The archive carries *every* version, tombstones included: the
store is append-only and a restore is a point-in-time recovery of it, so a
name an operator retired comes back retired.

The substrate is required: no `mycelium.db`, no export. Individual unreadable
prompt text sections can fall back to packaged defaults, but privileged review
and model settings cannot be omitted safely. An unreadable configuration DB
fails export; required settings sections are validated before restore replaces
an existing target. Older archives without those sections retain their defaults.

"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from . import auth, databases, docs_store, documentation_archive, migrations, store
from .media_bytes import BlobKey, Blobs

logger = logging.getLogger(__name__)


# Archives carry the schema version the substrate was at when exported.
# Sourced from the migration runner so the two stay in lock-step.
SCHEMA_VERSION = migrations.CURRENT_VERSION

# The editable prompt texts, alongside the substrate in the data dir.
if TYPE_CHECKING:
    from .draft_review_settings import ControlSnapshot
    from .model_settings import ModelSnapshot
    from .product_settings import Archive as ProductArchive

PROMPTS_DB_NAME = "mycelium-prompts.db"


MEDIA_FLAG = "includes_media"
_MEDIA_MEMBER = "media.jsonl"
_MEDIA_BYTES_DIR = "media"
#: Where import unpacks the bytes an earlier build wrote inside `media.jsonl`.
_LEGACY_MEDIA_BYTES_DIR = "media-legacy"

# Tables exported in dependency order. The same order is used on import,
# so foreign keys resolve naturally. Internal mechanism tables that
# depend on others (when_nodes, *_vector_ids) appear after their parents.
_DATA_TABLES: tuple[str, ...] = (
    "entities",
    "names",
    "statements",
    "statement_audience_labels",
    "audience_label_queue",
    "curation_attempts",
    "automation_stops",
    "statement_mentions",
    "pending_mentions",
    "mention_recompute_queue",
    "statement_links",
    "when_nodes",
    "entity_links",
    "entity_duplicate_dismissals",
    "statement_kind_glossary",
    "statement_link_type_glossary",
    "entity_link_type_glossary",
    "link_type_aliases",
    "knowledge_gaps",
    "reviewed_draft_applications",
)

_ONTOLOGY_CONFIG_TABLES: tuple[str, ...] = (
    "statement_kind_glossary",
    "statement_link_type_glossary",
    "entity_link_type_glossary",
    "link_type_aliases",
)

# *_vector_ids are gated on --include-vectors. When vectors aren't
# included the indexes (and these mappings) will be rebuilt by the
# importer from text via embed.
_VECTOR_ID_TABLES: tuple[str, ...] = (
    "statement_vector_ids",
    "name_vector_ids",
)

_VECTOR_FILES: tuple[str, ...] = (
    "mycelium.vec",
    "mycelium-names.vec",
)

# Each row dict is tagged with `_kind` so the import dispatcher knows
# which table to insert into. _kind is the singular form (entity, name,
# statement, ...) so a future hand-edited export reads more naturally.
_TABLE_TO_KIND: dict[str, str] = {
    "entities": "entity",
    "names": "name",
    "statements": "statement",
    "statement_audience_labels": "statement_audience_label",
    "audience_label_queue": "audience_label_job",
    "curation_attempts": "curation_attempt",
    "automation_stops": "automation_stop",
    "statement_mentions": "statement_mention",
    "pending_mentions": "legacy_mention_decision",
    "mention_recompute_queue": "mention_recompute",
    "statement_links": "statement_link",
    "when_nodes": "when_node",
    "entity_links": "entity_link",
    "entity_duplicate_dismissals": "entity_duplicate_dismissal",
    "statement_kind_glossary": "statement_kind_glossary_entry",
    "statement_link_type_glossary": "statement_link_type_glossary_entry",
    "entity_link_type_glossary": "entity_link_type_glossary_entry",
    "link_type_aliases": "link_type_alias",
    "knowledge_gaps": "knowledge_gap",
    "reviewed_draft_applications": "reviewed_draft_application",
    "statement_vector_ids": "statement_vector_id",
    "name_vector_ids": "name_vector_id",
}
_KIND_TO_TABLE: dict[str, str] = {v: k for k, v in _TABLE_TO_KIND.items()}


def _migrate_drafts(conn: sqlite3.Connection) -> None:
    from . import drafts_store

    drafts_store.migrate(conn)


def _migrate_prompts(conn: sqlite3.Connection) -> None:
    from . import prompt_store

    prompt_store.migrate(conn)


def _migrate_media(conn: sqlite3.Connection) -> None:
    from . import media_store

    media_store.migrate(conn)


def _migrate_auth(conn: sqlite3.Connection) -> None:
    from . import auth_store

    auth_store.migrate(conn)


@dataclass(frozen=True)
class _Section:
    """Whole tables from one auxiliary database, archived as one JSONL member.

    A restore replaces these tables only when the archive carries the member,
    so an archive from before the section existed leaves the target's rows
    (for auth: who can log in) alone."""

    member: str
    db_name: str
    tables: tuple[str, ...]  # parents before children
    migrate: Callable[[sqlite3.Connection], None]
    manifest_flag: str


_SECTIONS: tuple[_Section, ...] = (
    _Section(
        "auth.jsonl",
        "mycelium-auth.db",
        ("users", "oauth_clients", "mcp_tokens", "oauth_refresh_tokens", "invites"),
        _migrate_auth,
        "includes_auth",
    ),
    _Section(
        "drafts.jsonl",
        documentation_archive.DB_NAME,
        (
            "drafts",
            "draft_ops",
            "draft_reviews",
            "draft_applications",
            "draft_decisions",
            "draft_review_runs",
            "ai_usage",
            "ingest_runs",
        ),
        _migrate_drafts,
        "includes_drafts",
    ),
    _Section(
        "shipped-prompt-texts.jsonl",
        PROMPTS_DB_NAME,
        ("shipped_prompt_texts",),
        _migrate_prompts,
        "includes_shipped_prompt_texts",
    ),
    _Section(
        _MEDIA_MEMBER,
        "mycelium-media.db",
        ("media_items", "media_attachments"),
        _migrate_media,
        MEDIA_FLAG,
    ),
)

#: The column of each auth table that names a role. A role this build does
#: not have is refused: no check could rank the account it would create.
_ROLE_COLUMNS: dict[str, str] = {
    "users": "role",
    "mcp_tokens": "scope",
    "invites": "role",
}

# Tables an archive deliberately leaves behind, by database file. Anything
# not listed here (or SQLite-internal) must survive export → import.
UNARCHIVED_TABLES: dict[str, dict[str, str]] = {
    "mycelium-auth.db": {
        "oauth_codes": "single-use authorization codes that expire in a minute",
        "oauth_consents": "pending consent screens that expire within minutes",
    },
    "mycelium-prompts.db": {
        "site_uploads": (
            "a restored instance must not delete files based on another instance’s upload history"
        ),
        "instance_settings_migrations": (
            "marks that the instance saved its default settings; restore sets "
            "it again after the archive's settings"
        ),
    },
    "mycelium-media.db": {
        "media_uploads": ("single-use upload links that expire within fifteen minutes"),
        "media_blobs": (
            "bytes as builds before the byte store kept them; archived from "
            "the byte store instead"
        ),
        "media_byte_store": (
            "which byte store the instance uses; a restored instance records "
            "the one it is configured for"
        ),
    },
    "mycelium.db": {
        "curation_claims": (
            "half-hour leases outside agents hold on curation work; an agent "
            "re-claims after a restore"
        ),
    },
    "mycelium-ops.db": {
        "operations": (
            "telemetry from the removed operation ledger; left on older "
            "instances and no longer written or read"
        ),
    },
}


# --- export -----------------------------------------------------------------


def export_substrate(
    data_dir: Path,
    out_path: Path,
    *,
    include_history: bool = True,
    include_vectors: bool = True,
    include_media: bool = True,
) -> dict[str, Any]:
    """Snapshot the substrate at `data_dir` to a .tar.gz at `out_path`.

    `include_media=False` leaves screenshots and recordings out, which keeps
    the archive small; restoring it leaves the instance without media.

    Returns the manifest dict (also written into the archive) so callers
    (scheduled-backup wrappers, integration tests) can verify what they
    just wrote without reopening the archive.
    """
    data_dir = Path(data_dir)
    out_path = Path(out_path)

    db_path = data_dir / "mycelium.db"
    if not db_path.exists():
        raise FileNotFoundError(f"no substrate at {data_dir!r}")
    databases.require_openable(data_dir)
    history_db_path = data_dir / "mycelium-history.db"
    # Read everything via a fresh connection — never touch the live one
    # the running server (if any) may be using.
    with closing(store.connect(db_path)) as conn:
        with tempfile.TemporaryDirectory() as staging_str:
            staging = Path(staging_str)

            row_counts: dict[str, int] = {}
            # One read transaction, pinned before the first table: a server
            # writing meanwhile cannot leave a link in the archive whose
            # statement is not.
            conn.execute("BEGIN")
            conn.execute("SELECT 1 FROM sqlite_master").fetchone()
            with (staging / "data.jsonl").open("w", encoding="utf-8") as f:
                _write_tables(conn, f, _DATA_TABLES, row_counts)
                if include_vectors:
                    _write_tables(conn, f, _VECTOR_ID_TABLES, row_counts)
            conn.rollback()

            if include_history and history_db_path.exists():
                with closing(sqlite3.connect(history_db_path)) as history_conn:
                    history_conn.row_factory = sqlite3.Row
                    history_count = _write_history(
                        history_conn, staging / "history.jsonl"
                    )
                row_counts["history_events"] = history_count

            sections_included = {section.manifest_flag: False for section in _SECTIONS}
            prompts_count = None
            documentation_counts = None
            models_included = settings_included = products_included = False
            for section in _SECTIONS:
                path = data_dir / section.db_name
                if not path.exists() or (
                    not include_media and section.manifest_flag == MEDIA_FLAG
                ):
                    continue
                with _snapshot(path) as snapshot:
                    section.migrate(snapshot)
                    _write_section(section, snapshot, staging, row_counts)
                    sections_included[section.manifest_flag] = True
                    if section.manifest_flag == MEDIA_FLAG:
                        _archive_media_bytes(snapshot, data_dir, staging)
                    if section.db_name == PROMPTS_DB_NAME:
                        prompts_count = _archive_prompts(
                            snapshot, staging / "prompts.jsonl"
                        )
                        if prompts_count is not None:
                            row_counts["prompt_texts"] = prompts_count
                        models_included, settings_included, products_included = (
                            _archive_instance_settings(snapshot, staging)
                        )
                    elif section.db_name == documentation_archive.DB_NAME:
                        docs_store.migrate(snapshot)
                        documentation_counts = documentation_archive.write(
                            snapshot, staging
                        )
                        row_counts.update(documentation_counts)

            if include_vectors:
                vectors_dir = staging / "vectors"
                vectors_dir.mkdir()
                for vf in _VECTOR_FILES:
                    src = data_dir / vf
                    if src.exists():
                        shutil.copy2(src, vectors_dir / vf)
                        metadata = data_dir / f"{vf}.meta.json"
                        if metadata.exists():
                            shutil.copy2(metadata, vectors_dir / metadata.name)

            manifest = {
                "schema_version": SCHEMA_VERSION,
                "exported_at": _now_iso(),
                "includes_history": include_history and history_db_path.exists(),
                "includes_prompts": prompts_count is not None,
                **sections_included,
                "includes_draft_review_settings": settings_included,
                "includes_model_settings": models_included,
                "includes_product_settings": products_included,
                "includes_documentation": documentation_counts is not None,
                "includes_vectors": include_vectors,
                "row_counts": row_counts,
            }
            (staging / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8"
            )

            _make_archive(staging, out_path)
            return manifest


@contextmanager
def _snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """Copy an auxiliary database into memory, so the copy can be migrated
    to this build's shape without touching the live file."""
    with closing(sqlite3.connect(":memory:")) as snapshot:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as source:
            source.backup(snapshot)
        snapshot.row_factory = sqlite3.Row
        yield snapshot


def _write_tables(
    conn: sqlite3.Connection,
    fp: TextIO,
    tables: tuple[str, ...],
    row_counts: dict[str, int],
    kinds: dict[str, str] = _TABLE_TO_KIND,
) -> None:
    """Dump each table to JSONL, tagged with `_kind`. Ordering within a
    table is by rowid so autoincrement parents precede their children
    (e.g., when_nodes parent nodes have lower node_ids than their
    descendants — assigned by AUTOINCREMENT in insert order)."""
    for table in tables:
        kind = kinds[table]
        count = 0
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            payload: dict[str, Any] = {"_kind": kind}
            for col in row.keys():
                value = row[col]
                payload[col] = (
                    {"$b64": base64.b64encode(value).decode("ascii")}
                    if isinstance(value, bytes)
                    else value
                )
            fp.write(json.dumps(payload) + "\n")
            count += 1
        row_counts[table] = count


def _write_section(
    section: _Section,
    conn: sqlite3.Connection,
    staging: Path,
    row_counts: dict[str, int],
) -> None:
    """Dump a section's tables from the migrated database snapshot."""
    with (staging / section.member).open("w", encoding="utf-8") as fp:
        _write_tables(
            conn, fp, section.tables, row_counts, {t: t for t in section.tables}
        )


def _archive_media_bytes(
    snapshot: sqlite3.Connection, data_dir: Path, staging: Path
) -> None:
    """Write each item's bytes as its own archive member, read from the
    instance's byte store."""
    from . import media_bytes, media_store

    blobs = media_bytes.configured(data_dir)
    media_store.check_store(snapshot, blobs, record=False)
    absent: list[str] = []
    damaged: list[str] = []
    for row in snapshot.execute("SELECT id, sha256 FROM media_items ORDER BY id"):
        try:
            key = media_store.key(row)
        except ValueError:
            absent.append(str(row["id"]))
            continue
        data = media_bytes.read(blobs, key)
        if data is None and _media_changed(data_dir, key):
            raise ValueError(
                f"Media {key.media_id} was replaced or deleted while the export "
                "ran, so the archive would miss its bytes. Run the export again."
            )
        if data is None and _awaits_move(snapshot, key):
            raise ValueError(
                f"The bytes of media {key.media_id} are still in the media "
                "database, where an earlier build kept them. Start the instance "
                "once on this build, which moves them, then export."
            )
        if data is None:
            absent.append(key.media_id)
            continue
        if hashlib.sha256(data).hexdigest() != key.sha256:
            # An import refuses a whole archive over one such member.
            damaged.append(key.media_id)
            continue
        target = staging / _MEDIA_BYTES_DIR / key.media_id / key.sha256
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
    if damaged:
        logger.warning(
            "the byte store's bytes for media %s do not match the content "
            "hash; the archive carries these items without them",
            ", ".join(damaged),
        )
    if absent:
        logger.warning(
            "the byte store holds no bytes for media %s; the archive carries "
            "these items without them",
            ", ".join(absent),
        )


def _awaits_move(snapshot: sqlite3.Connection, key: BlobKey) -> bool:
    """Whether startup has yet to move the item's bytes to the byte store.
    Bytes that do not match the item's hash are never moved."""
    held = snapshot.execute(
        "SELECT data FROM media_blobs WHERE media_id = ?", (key.media_id,)
    ).fetchone()
    return held is not None and hashlib.sha256(held[0]).hexdigest() == key.sha256


def _media_changed(data_dir: Path, key: BlobKey) -> bool:
    """Whether the live item no longer has the content the snapshot named."""
    from . import media_store

    with closing(sqlite3.connect(data_dir / media_store.DB_NAME)) as live:
        now = live.execute(
            "SELECT sha256 FROM media_items WHERE id = ?", (key.media_id,)
        ).fetchone()
    return now is None or now[0] != key.sha256


def _write_history(conn: sqlite3.Connection, out_path: Path) -> int:
    """Dump every history event row, one JSONL line per event. Returns
    rows written."""
    count = 0
    with out_path.open("w", encoding="utf-8") as fp:
        for row in conn.execute("SELECT * FROM history_events ORDER BY event_id"):
            payload: dict[str, Any] = {"_kind": "history_event"}
            for col in row.keys():
                payload[col] = row[col]
            fp.write(json.dumps(payload) + "\n")
            count += 1
    return count


def _archive_prompts(conn: sqlite3.Connection, out_path: Path) -> int | None:
    """Dump every prompt-text row to JSONL. Returns rows written, or None
    when the archive carries no prompts section at all.

    Rows that cannot be serialized (such as a BLOB where text belongs) omit
    this member without aborting export. Restoring without prompt texts
    re-seeds the packaged defaults at startup. Configuration settings from
    the same snapshot are still required to serialize successfully."""
    try:
        return _write_prompts(conn, out_path)
    except Exception:
        logger.warning(
            "could not read prompt texts; the archive carries none",
            exc_info=True,
        )
        out_path.unlink(missing_ok=True)
        return None


def _write_prompts(conn: sqlite3.Connection, out_path: Path) -> int:
    """Dump the whole `prompt_texts` table — every version of every name,
    tombstones included — one JSONL line per row. Returns rows written.

    Ordered by (type, name, version) so a hand-read archive shows each
    name's history in the order it was written."""
    count = 0
    with out_path.open("w", encoding="utf-8") as fp:
        for row in conn.execute(
            "SELECT * FROM prompt_texts ORDER BY type, name, version"
        ):
            payload: dict[str, Any] = {"_kind": "prompt_text"}
            for col in row.keys():
                payload[col] = row[col]
            fp.write(json.dumps(payload) + "\n")
            count += 1
    return count


def _archive_instance_settings(
    conn: sqlite3.Connection, staging: Path
) -> tuple[bool, bool, bool]:
    return (
        _archive_model_settings(conn, staging / "model-settings.json"),
        _archive_review_settings(conn, staging / "draft-review-settings.json"),
        _archive_product_settings(conn, staging / "product-settings.json"),
    )


def _archive_review_settings(conn: sqlite3.Connection, out_path: Path) -> bool:
    from . import draft_review_settings

    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'draft_review_settings'"
    ).fetchone()
    if (
        table is None
        or conn.execute("SELECT 1 FROM draft_review_settings").fetchone() is None
    ):
        return False
    settings = draft_review_settings.load_controls(conn)
    out_path.write_text(settings.model_dump_json(), encoding="utf-8")
    return True


def _archived_review_settings(staging: Path, required: bool) -> ControlSnapshot | None:
    from .draft_review_settings import ControlSnapshot, read_stored

    path = staging / "draft-review-settings.json"
    if not path.exists():
        if required:
            raise ValueError("Archive is missing its saved draft review settings")
        return None
    snapshot = read_stored(ControlSnapshot, path.read_text(encoding="utf-8"))
    if snapshot.source != "saved" or snapshot.revision < 1:
        raise ValueError("Archive contains invalid saved draft review settings")
    return snapshot


def _restore_review_settings(
    conn: sqlite3.Connection, settings: ControlSnapshot
) -> None:
    from .draft_review_settings import Controls

    body = Controls.model_validate(settings.model_dump(exclude={"revision", "source"}))
    conn.execute(
        "INSERT INTO draft_review_settings(singleton, revision, body_json) VALUES (1, ?, ?)",
        (settings.revision, body.model_dump_json()),
    )


def _archive_model_settings(conn: sqlite3.Connection, out_path: Path) -> bool:
    from . import model_settings

    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_settings'"
        ).fetchone()
        is None
    ):
        return False
    rows = conn.execute("SELECT action FROM model_settings ORDER BY action").fetchall()
    saved = []
    for row in rows:
        if row["action"] not in model_settings.ACTIONS:
            raise ValueError("Unknown saved model action; cannot archive configuration")
        saved.append(
            model_settings.get(row["action"], conn=conn).model_dump(mode="json")
        )
    if not saved:
        return False
    out_path.write_text(json.dumps(saved), encoding="utf-8")
    return True


def _archived_model_settings(staging: Path, required: bool) -> list[ModelSnapshot]:
    from pydantic import TypeAdapter

    from .model_settings import ModelSnapshot

    path = staging / "model-settings.json"
    if not path.exists():
        if required:
            raise ValueError("Archive is missing its saved model settings")
        return []
    saved = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(saved, list):
        raise ValueError("Archive contains invalid saved model settings")
    snapshots = TypeAdapter(list[ModelSnapshot]).validate_python(saved)
    if any(item.source != "saved" or item.revision < 1 for item in snapshots):
        raise ValueError("Archive contains invalid saved model settings")
    if len({item.action for item in snapshots}) != len(snapshots):
        raise ValueError("Archive contains duplicate model settings")
    return snapshots


def _restore_model_settings(
    conn: sqlite3.Connection, settings: list[ModelSnapshot]
) -> None:
    from . import model_settings

    for item in settings:
        body = model_settings.Selection(
            provider=item.provider,
            claude_model=item.claude_model,
            openai_model=item.openai_model,
            claude_reasoning_effort=item.claude_reasoning_effort,
            openai_reasoning_effort=item.openai_reasoning_effort,
        )
        conn.execute(
            "INSERT INTO model_settings VALUES (?, ?, ?)",
            (item.action, item.revision, body.model_dump_json()),
        )


def _make_archive(staging: Path, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only before any byte lands: the archive carries token hashes and
    # live invite links.
    os.close(os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    out_path.chmod(0o600)
    with tarfile.open(out_path, "w:gz") as tar:
        for item in sorted(staging.rglob("*")):
            if item.is_file():
                tar.add(item, arcname=str(item.relative_to(staging)))


# --- import -----------------------------------------------------------------


class ArchiveRefused(ValueError):
    """The archive holds data this build does not restore."""


def _check_restore_target(data_dir: Path, *, force: bool) -> bool:
    """Refuse a target a restore must not replace, reading it only. Returns
    whether it holds an instance to snapshot and wipe first."""
    db_path = data_dir / "mycelium.db"
    if not db_path.exists() and not any(
        (data_dir / name).exists()
        for name in (PROMPTS_DB_NAME, *(section.db_name for section in _SECTIONS))
    ):
        return False
    if not force:
        raise FileExistsError(
            f"data dir {data_dir!r} already contains an instance; "
            "pass force=True to clobber (auto-snapshots first)"
        )
    if not db_path.exists() and (data_dir / documentation_archive.DB_NAME).exists():
        raise ValueError(
            "Cannot safely overwrite documentation without its substrate database. "
            "Restore into an empty directory instead."
        )
    if db_path.exists():
        databases.require_openable(data_dir)
    return True


def _prepare_restore_target(data_dir: Path, *, force: bool) -> None:
    # Checked again: the target may have gained an instance since.
    if _check_restore_target(data_dir, force=force):
        if (data_dir / "mycelium.db").exists():
            _safety_snapshot(data_dir)
        _wipe_data_dir(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)


def import_substrate(
    archive_path: Path,
    data_dir: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Restore an archive into `data_dir`. By default refuses to clobber an
    instance already there; `force=True` first auto-snapshots the current
    state to `<data_dir>.before-restore.<timestamp>.tar.gz` and then wipes
    the data dir.

    Substrate and prompt texts both count as "already there", and the wipe
    takes both — a restore makes the data dir be the archive, never a mix of
    two instances' steering texts. A dir holding prompt texts but no
    substrate has nothing `export_substrate` can snapshot, so forcing over
    one is the one restore that keeps no safety net.

    Returns the manifest read from the archive.
    """
    return _restore_archive(Path(archive_path), Path(data_dir), force=force)


def _restore_archive(
    archive_path: Path,
    data_dir: Path,
    *,
    force: bool,
    verification_store: Blobs | None = None,
) -> dict[str, Any]:
    db_path = data_dir / "mycelium.db"
    with tempfile.TemporaryDirectory() as staging_str:
        staging = Path(staging_str)
        with tarfile.open(archive_path, "r:gz") as tar:
            # `filter="data"` rejects unsafe paths (path traversal, absolute
            # paths, etc.) — the Python 3.14+ default. We make it explicit
            # so behavior is identical on 3.11 through 3.14+.
            tar.extractall(staging, filter="data")

        manifest_path = staging / "manifest.json"
        if not manifest_path.exists():
            raise ValueError("archive has no manifest.json — not a mycelium export")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(
                "archive manifest must be a JSON object — not a mycelium export"
            )
        archive_schema_version = manifest.get("schema_version")
        if not isinstance(archive_schema_version, int) or isinstance(
            archive_schema_version, bool
        ):
            raise ValueError(
                f"archive schema_version {archive_schema_version!r} unsupported "
                "(not a valid mycelium export)"
            )
        if archive_schema_version < migrations.FLOOR_VERSION:
            raise migrations.BelowUpgradeFloor(
                f"This archive was exported at schema version "
                f"{archive_schema_version}; this build imports one exported by "
                f"{migrations.FLOOR_RELEASE} (schema version "
                f"{migrations.FLOOR_VERSION}) or newer. Nothing was changed. "
                f"Restore it on {migrations.FLOOR_RELEASE}, export it again "
                "there, then import that archive."
            )
        if archive_schema_version > SCHEMA_VERSION:
            raise ValueError(
                f"archive schema_version {archive_schema_version} is newer than "
                f"this build's schema_version {SCHEMA_VERSION}; this build is too "
                "old for the archive"
            )
        if verification_store is not None:
            _check_archive_members(staging, manifest)
        _check_restore_target(data_dir, force=force)
        review_settings = _archived_review_settings(
            staging, bool(manifest.get("includes_draft_review_settings"))
        )
        models = _archived_model_settings(
            staging, bool(manifest.get("includes_model_settings"))
        )
        products = _archived_product_settings(
            staging, bool(manifest.get("includes_product_settings"))
        )
        documentation = documentation_archive.prepare(
            staging, required=bool(manifest.get("includes_documentation"))
        )
        with_history = bool(manifest.get("includes_history"))
        _check_substrate_loads(staging, history=with_history)
        _unpack_legacy_media_bytes(staging)
        sections = {
            section: rows
            for section in _SECTIONS
            if (rows := _prepare_section(section, staging)) is not None
        }
        media_restore = next(
            (
                _prepare_media_restore(staging, rows, data_dir, verification_store)
                for section, rows in sections.items()
                if section.manifest_flag == MEDIA_FLAG
            ),
            None,
        )
        _prepare_restore_target(data_dir, force=force)
        from . import product_settings, prompt_store

        # Restore relational data into a fresh DB. History DB is only
        # attached when the archive carries one — keeps the import side
        # symmetric with how `connect` works at runtime.
        history_db_path = data_dir / "mycelium-history.db" if with_history else None
        with closing(store.connect(db_path, history_path=history_db_path)) as conn:
            _load_substrate(conn, staging, history=with_history)

        # Prompt texts: keyed on the section actually being in the archive,
        # not on what the manifest claims, so a truncated archive degrades
        # the same way one exported without prompts does.
        prompts_jsonl = staging / "prompts.jsonl"
        with closing(prompt_store.connect(data_dir / PROMPTS_DB_NAME)) as settings_db:
            prompt_store.migrate(settings_db)
            if prompts_jsonl.exists():
                _restore_prompts(settings_db, prompts_jsonl)
            with prompt_store._writing(settings_db):
                if review_settings is not None:
                    _restore_review_settings(settings_db, review_settings)
                _restore_model_settings(settings_db, models)
                if products is not None:
                    product_settings.restore(settings_db, products)
            prompt_store.initialize_settings(settings_db)
        _restore_sections(data_dir, sections, media_restore)
        documentation_archive.restore(data_dir, documentation)

        # Vector files: copy back if present in the archive and consistent
        # with it. Otherwise leave the data dir without them; the server's
        # next `init()` rebuilds each missing index by re-embedding the
        # stored statement or name text.
        vectors_src = staging / "vectors"
        if vectors_src.is_dir():
            with closing(store.connect(db_path)) as conn:
                mapped = {
                    vf: {
                        row[0] for row in conn.execute(f"SELECT vector_id FROM {table}")
                    }
                    for vf, table in zip(_VECTOR_FILES, _VECTOR_ID_TABLES, strict=True)
                }
            for vf in _VECTOR_FILES:
                src = vectors_src / vf
                if src.exists() and _index_matches(src, mapped[vf]):
                    shutil.copy2(src, data_dir / vf)
                    metadata = vectors_src / f"{vf}.meta.json"
                    if metadata.exists():
                        shutil.copy2(metadata, data_dir / metadata.name)

        return manifest


def _check_archive_members(staging: Path, manifest: dict[str, object]) -> None:
    members = {
        **{section.manifest_flag: section.member for section in _SECTIONS},
        "includes_history": "history.jsonl",
        "includes_prompts": "prompts.jsonl",
        "includes_documentation": documentation_archive.FILE_NAME,
        "includes_model_settings": "model-settings.json",
        "includes_product_settings": "product-settings.json",
        "includes_draft_review_settings": "draft-review-settings.json",
    }
    for flag, member in members.items():
        present = (staging / member).is_file()
        if manifest.get(flag, False) is not present:
            raise ArchiveRefused(
                f"{member} is {'unexpected' if present else 'missing'} according to {flag}"
            )


def _verify_media(conn: sqlite3.Connection, blobs: Blobs) -> int:
    verified = 0
    for media_id, sha256, size in conn.execute(
        "SELECT id, sha256, byte_size FROM media_items"
    ):
        chunks = blobs.open(BlobKey(media_id, sha256))
        if chunks is None:
            raise ArchiveRefused(f"missing restored bytes for media {media_id}")
        digest = hashlib.sha256()
        length = 0
        for chunk in chunks:
            digest.update(chunk)
            length += len(chunk)
        if length != size or digest.hexdigest() != sha256:
            raise ArchiveRefused(
                f"restored media {media_id} has the wrong size or content hash"
            )
        verified += 1
    return verified


@dataclass(frozen=True)
class Verification:
    databases: int
    tables: int
    rows: int
    media: int | None


def _archive_tables(manifest: dict[str, object]) -> dict[str, list[str]]:
    tables = {databases.SUBSTRATE: list(_DATA_TABLES)}
    if manifest.get("includes_vectors"):
        tables[databases.SUBSTRATE].extend(_VECTOR_ID_TABLES)
    if manifest.get("includes_history"):
        tables["mycelium-history.db"] = ["history_events"]
    for section in _SECTIONS:
        if manifest.get(section.manifest_flag):
            tables.setdefault(section.db_name, []).extend(section.tables)
    if manifest.get("includes_documentation"):
        tables.setdefault(documentation_archive.DB_NAME, []).extend(
            documentation_archive.TABLES
        )
    tables.setdefault(PROMPTS_DB_NAME, [])
    if manifest.get("includes_prompts"):
        tables[PROMPTS_DB_NAME].append("prompt_texts")
    return tables


def verify_backup(archive_path: Path) -> Verification:
    """Exercise the importer offline, then check what actually landed on disk."""
    from . import media_bytes, media_store

    with tempfile.TemporaryDirectory(prefix="mycelium-verify-") as root:
        data_dir = Path(root)
        blobs = media_bytes.DirectoryBlobs(data_dir / media_bytes.DIRECTORY)
        manifest = _restore_archive(
            archive_path, data_dir, force=False, verification_store=blobs
        )
        counts = manifest.get("row_counts")
        if not isinstance(counts, dict) or not counts:
            raise ArchiveRefused("manifest has no row_counts")

        tables = _archive_tables(manifest)
        actual: dict[str, int] = {}
        media = None
        for filename, names in tables.items():
            with closing(databases.read_only(data_dir / filename)) as conn:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise ArchiveRefused(
                        f"{filename} failed integrity check: {integrity}"
                    )
                orphan = conn.execute("PRAGMA foreign_key_check").fetchone()
                if orphan:
                    raise ArchiveRefused(
                        f"{filename} has a broken reference in {orphan[0]} row {orphan[1]}"
                    )
                for name in names:
                    actual[name] = conn.execute(
                        f"SELECT count(*) FROM {name}"
                    ).fetchone()[0]
                if filename == media_store.DB_NAME:
                    media = _verify_media(conn, blobs)
                    if "media_blobs" in counts:
                        # Earlier exports counted the bytes as rows in the media DB.
                        actual["media_blobs"] = media
        for name, expected in counts.items():
            if name not in actual:
                raise ArchiveRefused(f"no restored table for {name}")
            if type(expected) is not int or expected != actual[name]:
                raise ArchiveRefused(
                    f"{name}: expected {expected} rows, restored {actual[name]}"
                )
        for name, count in actual.items():
            # New tables added since the export can be empty on restore.
            if name not in counts and (count or name in _DATA_TABLES):
                raise ArchiveRefused(f"manifest missing row count for {name}")
        return Verification(len(tables), len(counts), sum(actual.values()), media)


def _load_substrate(conn: sqlite3.Connection, staging: Path, *, history: bool) -> None:
    """Create the substrate on `conn` and fill it from the archive."""
    store.migrate(conn)  # DDL + seed; owns its own commit
    with store.transaction(conn):
        # The archive's glossaries and aliases replace the seeds.
        for table in _ONTOLOGY_CONFIG_TABLES:
            conn.execute(f"DELETE FROM {table}")
        _load_data_jsonl(conn, staging / "data.jsonl")
        if history and (staging / "history.jsonl").exists():
            _load_history_jsonl(conn, staging / "history.jsonl")


def _check_substrate_loads(staging: Path, *, history: bool) -> None:
    """Prove the archive's substrate data loads into this build's schema,
    before a restore touches the target. The scratch database is on disk, so
    a large archive is not held in memory."""
    with (
        tempfile.TemporaryDirectory() as scratch_str,
        closing(
            store.connect(
                Path(scratch_str) / "mycelium.db",
                history_path=(
                    Path(scratch_str) / "mycelium-history.db" if history else None
                ),
            )
        ) as conn,
    ):
        try:
            _load_substrate(conn, staging, history=history)
        except (ValueError, sqlite3.Error, FileNotFoundError) as refused:
            raise ArchiveRefused(
                "The archive's substrate data does not load into this build's "
                f"schema: {refused}. An archive holds data in an older shape "
                "when its instance never finished a start on "
                f"{migrations.FLOOR_RELEASE}. Start that instance once on "
                f"{migrations.FLOOR_RELEASE} until it is ready, export it "
                "again, then import that archive. Nothing was changed."
            ) from refused


def _index_matches(path: Path, vector_ids: set[int]) -> bool:
    """Whether the index serves exactly the archived vector ids.

    Index files are copied after the database snapshot, so a write that
    lands in between leaves them disagreeing: a deleted statement's row is
    archived while its vector is gone. Such an index is rebuilt instead."""
    from . import vector

    index = vector.Index.load(path)
    live = {i for i in index.ids() if index.get_vector(i) is not None}
    if live == vector_ids:
        return True
    logger.warning(
        "%s disagrees with the archived vector ids; the next start rebuilds it",
        path.name,
    )
    return False


def _prepare_section(
    section: _Section, staging: Path
) -> dict[str, list[dict[str, Any]]] | None:
    """Parse a section and prove it loads into a fresh database, before a
    force restore touches the target. None when the archive lacks it."""
    path = staging / section.member
    if not path.exists():
        return None
    rows: dict[str, list[dict[str, Any]]] = {table: [] for table in section.tables}
    with path.open(encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{section.member} records must be JSON objects")
            table = row.pop("_kind", None)
            if table not in rows:
                raise ValueError(f"unknown record kind in {section.member}: {table!r}")
            role_column = _ROLE_COLUMNS.get(table)
            if role_column and not auth.is_valid_role(str(row.get(role_column))):
                raise ArchiveRefused(
                    f"{section.member} names a role this build does not have: "
                    f"{row.get(role_column)!r}"
                )
            rows[table].append(_decode_blobs(row))
    with closing(_connect_auxiliary(":memory:")) as conn:
        section.migrate(conn)
        _replace_section_rows(conn, section, rows)
    return rows


def _unpack_legacy_media_bytes(staging: Path) -> None:
    """Archives of earlier builds carry each item's bytes as a `media_blobs`
    record of `media.jsonl`. Move those out to files, leaving the member with
    the records this build restores into tables."""
    from . import media_bytes

    member = staging / _MEDIA_MEMBER
    if not member.exists():
        return
    kept = staging / f"{_MEDIA_MEMBER}.kept"
    with (
        member.open(encoding="utf-8") as source,
        kept.open("w", encoding="utf-8") as out,
    ):
        for line in source:
            row = json.loads(line) if '"media_blobs"' in line else None
            if not isinstance(row, dict) or row.get("_kind") != "media_blobs":
                out.write(line)
                continue
            media_id = row.get("media_id")
            data = _decode_blobs(row).get("data")
            if (
                not isinstance(media_id, str)
                or not media_bytes.MEDIA_ID.fullmatch(media_id)
                or not isinstance(data, bytes)
            ):
                raise ValueError(
                    f"{_MEDIA_MEMBER} holds a malformed media_blobs record"
                )
            target = staging / _LEGACY_MEDIA_BYTES_DIR / media_id
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(data)
    kept.replace(member)


def _restore_sections(
    data_dir: Path,
    sections: dict[_Section, dict[str, list[dict[str, Any]]]],
    media_restore: _MediaRestore | None,
) -> None:
    for section, rows in sections.items():
        with closing(_connect_auxiliary(data_dir / section.db_name)) as conn:
            section.migrate(conn)
            if section.manifest_flag == MEDIA_FLAG and media_restore is not None:
                # Before the rows that name them, so a restore that stops
                # here leaves no item without its bytes.
                media_restore.write(conn)
            _replace_section_rows(conn, section, rows)
            # Again, for the rewrites a migration makes to an older version's rows.
            section.migrate(conn)


@dataclass(frozen=True)
class _MediaRestore:
    """The archive's media bytes, checked, and the byte store they go to."""

    blobs: Blobs
    files: dict[BlobKey, Path]

    def write(self, conn: sqlite3.Connection) -> None:
        from . import media_store

        media_store.check_store(conn, self.blobs, record=True)
        for key, path in self.files.items():
            self.blobs.put(key, path.read_bytes())


def _prepare_media_restore(
    staging: Path,
    rows: dict[str, list[dict[str, Any]]],
    data_dir: Path,
    blobs: Blobs | None,
) -> _MediaRestore:
    """Check every item's bytes against its content hash, and the target's
    byte store against the one the target already uses, before a restore
    changes anything."""
    from . import media_bytes, media_store

    if blobs is None:
        blobs = media_bytes.configured(data_dir)
    existing = data_dir / media_store.DB_NAME
    if existing.exists():
        with closing(databases.read_only(existing)) as conn:
            conn.row_factory = sqlite3.Row
            media_store.check_store(conn, blobs, record=False)
    files: dict[BlobKey, Path] = {}
    absent: list[str] = []
    for row in rows["media_items"]:
        try:
            key = BlobKey(str(row.get("id")), str(row.get("sha256")))
        except ValueError:
            absent.append(str(row.get("id")))
            continue
        found = next(
            (
                path
                for path in (
                    staging / _MEDIA_BYTES_DIR / key.media_id / key.sha256,
                    staging / _LEGACY_MEDIA_BYTES_DIR / key.media_id,
                )
                if path.is_file()
            ),
            None,
        )
        if found is None:
            absent.append(key.media_id)
            continue
        if hashlib.sha256(found.read_bytes()).hexdigest() != key.sha256:
            if found.parent.name == _LEGACY_MEDIA_BYTES_DIR:
                # An earlier build archived whatever its database held.
                absent.append(key.media_id)
                continue
            raise ValueError(
                f"the archive's bytes for media {key.media_id} do not match "
                "its content hash"
            )
        files[key] = found
    if absent:
        logger.warning(
            "the archive carries no bytes for media %s; these items are "
            "restored without them",
            ", ".join(absent),
        )
    return _MediaRestore(blobs, files)


def _connect_auxiliary(path: Path | str) -> sqlite3.Connection:
    """Open an auxiliary database the way its stores do (rows, FKs, WAL)."""
    from . import drafts_store

    return drafts_store.connect(path)


def _replace_section_rows(
    conn: sqlite3.Connection,
    section: _Section,
    rows: dict[str, list[dict[str, Any]]],
) -> None:
    """Swap the section's tables for the archived rows in one transaction.

    Children are inserted before parents with foreign keys deferred to
    commit, so triggers that touch a parent on child insert (draft_ops bumps
    drafts.revision) find no parent yet and archived values land unchanged."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for table in reversed(section.tables):
            conn.execute(f"DELETE FROM {table}")
        for table in reversed(section.tables):
            columns = _table_columns(conn, table)
            for row in rows[table]:
                _insert_archived_row(
                    conn, row, table=table, columns=columns, source=section.member
                )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _decode_blobs(row: dict[str, Any]) -> dict[str, Any]:
    return {
        column: base64.b64decode(value["$b64"], validate=True)
        if isinstance(value, dict) and set(value) == {"$b64"}
        else value
        for column, value in row.items()
    }


def _table_columns(conn: sqlite3.Connection, table: str) -> frozenset[str]:
    """The columns `table` actually has — the allow-list an archived
    record's column names are checked against.

    `table` is one of this module's own literals, optionally schema-
    qualified (`history.history_events`), never a name from an archive."""
    schema, _, name = table.rpartition(".")
    prefix = f"{schema}." if schema else ""
    rows = conn.execute(f"PRAGMA {prefix}table_info({name})").fetchall()
    return frozenset(r["name"] for r in rows)


def _insert_archived_row(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    table: str,
    columns: frozenset[str],
    source: str,
) -> None:
    """Insert one archived record with the columns it carries.

    Those column names end up in the statement text, where a bound
    parameter cannot go — so they are checked against the destination
    table first, exact spelling and all. An archive is untrusted input,
    the same reason extraction runs with `filter="data"`. An unexpected
    name fails the restore; the caller's transaction is what keeps a
    refusal from leaving half a database behind."""
    cols = list(row)
    if not cols:
        raise ValueError(f"{source} record for {table} carries no columns")
    unknown = sorted(set(cols) - columns)
    if unknown:
        raise ValueError(
            f"{source} record names columns {table} does not have: {unknown!r}"
        )
    placeholders = ", ".join("?" * len(cols))
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})",
        [row[c] for c in cols],
    )


def _load_data_jsonl(conn: sqlite3.Connection, path: Path) -> None:
    """Stream the JSONL back into the freshly-migrated DB. Each line
    becomes an INSERT into the table its `_kind` resolves to."""
    columns = {t: _table_columns(conn, t) for t in _KIND_TO_TABLE.values()}
    with path.open("r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("data.jsonl records must be JSON objects")
            kind = row.pop("_kind", None)
            table = _KIND_TO_TABLE.get(kind) if isinstance(kind, str) else None
            if table is None:
                raise ValueError(f"unknown record kind in archive: {kind!r}")
            if table == "link_type_aliases" and "direction" not in row:
                raise ValueError(
                    "data.jsonl link_type_alias record has no direction; "
                    "direction is archived data and may not be defaulted"
                )
            _insert_archived_row(
                conn,
                _decode_blobs(row),
                table=table,
                columns=columns[table],
                source="data.jsonl",
            )


def _restore_prompts(conn: sqlite3.Connection, path: Path) -> None:
    """Rebuild the prompt texts from the archive's rows.

    Every archived version is inserted exactly as it was written — ids,
    version numbers and tombstones included — so the restored store is the
    one that was backed up rather than a flattened copy of its current
    rows. Nothing is rewritten in place: the store is append-only, and a
    restore appends nothing of its own.

    All-or-nothing, and never fatal. An unreadable or conflicting section
    rolls back to an empty store and logs, because by this point the
    substrate has already landed and an instance whose steering texts fall
    back to the packaged seeds is worth far more than a failed restore."""
    from . import prompt_store

    try:
        with prompt_store._writing(conn):
            _insert_prompt_rows(conn, path)
    except Exception:
        logger.warning(
            "could not restore prompt texts from the archive; the instance "
            "comes back with none and startup re-seeds its packaged defaults",
            exc_info=True,
        )


def _insert_prompt_rows(conn: sqlite3.Connection, path: Path) -> None:
    """Insert each archived prompt-text row with the columns it carries."""
    columns = _table_columns(conn, "prompt_texts")
    with path.open("r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            kind = row.pop("_kind", None)
            if kind != "prompt_text":
                raise ValueError(f"unknown record kind in prompts.jsonl: {kind!r}")
            _insert_archived_row(
                conn,
                row,
                table="prompt_texts",
                columns=columns,
                source="prompts.jsonl",
            )


def _load_history_jsonl(conn: sqlite3.Connection, path: Path) -> None:
    """Insert each archived audit event into the attached history DB."""
    table = "history.history_events"
    columns = _table_columns(conn, table)
    with path.open("r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("history.jsonl records must be JSON objects")
            row.pop("_kind", None)
            _insert_archived_row(
                conn,
                row,
                table=table,
                columns=columns,
                source="history.jsonl",
            )


# --- helpers ---------------------------------------------------------------


def _safety_snapshot(data_dir: Path) -> Path:
    """Snapshot the current data dir before --force clobbers it. The
    archive lands next to (not inside) the data dir so the wipe doesn't
    eat the safety net."""
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = data_dir.parent / f"{data_dir.name}.before-restore.{timestamp}.tar.gz"
    export_substrate(data_dir, out, include_history=True, include_vectors=True)
    return out


def _wipe_data_dir(data_dir: Path) -> None:
    """Remove every mycelium-owned file from `data_dir`. Other files
    (user notes, unrelated content) are left alone — we don't `rm -rf`
    a directory we don't fully own."""
    for name in (
        "mycelium.db",
        "mycelium-history.db",
        PROMPTS_DB_NAME,
        *_VECTOR_FILES,
        *(f"{name}.meta.json" for name in _VECTOR_FILES),
    ):
        target = data_dir / name
        if target.exists():
            target.unlink()
    # SQLite WAL and shm sidecars (if WAL mode ever gets enabled).
    for sidecar in data_dir.glob("mycelium*.db-*"):
        sidecar.unlink()


def _now_iso() -> str:
    t = datetime.now(UTC)
    return f"{t.strftime('%Y-%m-%dT%H:%M:%S')}.{t.microsecond // 1000:03d}Z"


def _archive_product_settings(conn: sqlite3.Connection, path: Path) -> bool:
    from . import product_settings

    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'product_settings'"
    ).fetchone():
        return False
    path.write_text(product_settings.archive(conn).model_dump_json(), encoding="utf-8")
    return True


def _archived_product_settings(staging: Path, required: bool) -> ProductArchive | None:
    from .product_settings import Archive

    path = staging / "product-settings.json"
    if not path.exists():
        if required:
            raise ValueError("Archive is missing product-settings.json")
        return None
    return Archive.model_validate_json(path.read_text(encoding="utf-8"))
