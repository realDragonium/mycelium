"""Export → import round-trip tests.

Builds a small substrate, exports it, restores into a fresh data dir,
and verifies every row survives. Also covers the opt-out flags, the
fresh-dir refusal, the --force safety snapshot, and the prompt texts
that ride along with the substrate — every version of them, and what
happens when that part of the archive is missing or unreadable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

import media_samples
from backup_helpers import _seed_substrate
from mycelium import (
    auth_store,
    backup,
    docs_store,
    draft_review_store,
    drafts_store,
    media_bytes,
    media_store,
    migrations,
    prompt_store,
    store,
    vector,
)
from mycelium.media_bytes import BlobKey

# Build the substrate via the same store helpers normal writes go
# through, so audit columns and history events populate naturally.


@pytest.fixture(autouse=True)
def _reset_actor():
    store.set_actor(None)
    yield
    store.set_actor(None)


def _seed_prompts(data_dir):
    """An edited doctrine (three versions) plus a retired guideline set —
    the two shapes a restore has to bring back: the newest text, and a name
    whose newest version is a tombstone."""
    conn = prompt_store.connect(data_dir / backup.PROMPTS_DB_NAME)
    prompt_store.migrate(conn)
    try:
        for text in ("packaged default", "operator edit", "sharper edit"):
            prompt_store.save(conn, type="doctrine", name="ingest", text=text)
        prompt_store.save(conn, type="guidelines", name="tutorial", text="g1")
        prompt_store.delete(conn, type="guidelines", name="tutorial")
    finally:
        conn.close()


def _prompt_rows(data_dir):
    conn = prompt_store.connect(data_dir / backup.PROMPTS_DB_NAME)
    try:
        return list(
            conn.execute(
                "SELECT * FROM prompt_texts ORDER BY type, name, version"
            ).fetchall()
        )
    finally:
        conn.close()


def _repack(archive: Path, work: Path, out: Path, mutate: Callable[[Path], None]):
    """Unpack `archive`, let `mutate` edit the extracted tree, repack to
    `out` — how a damaged or hand-edited archive is simulated."""
    work.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(work, filter="data")
    mutate(work)
    with tarfile.open(out, "w:gz") as tar:
        for item in sorted(work.rglob("*")):
            if item.is_file():
                tar.add(item, arcname=str(item.relative_to(work)))
    return out


def _row_count(data_dir, table, *, history=False):
    if history:
        conn = store.connect(
            data_dir / "mycelium.db",
            history_path=data_dir / "mycelium-history.db",
        )
        n = conn.execute(f"SELECT COUNT(*) AS n FROM history.{table}").fetchone()["n"]
    else:
        conn = store.connect(data_dir / "mycelium.db")
        n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    conn.close()
    return n


# --- export -----------------------------------------------------------------


def test_export_creates_archive_with_manifest(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive)
    assert archive.exists()

    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
    assert "manifest.json" in names
    assert "data.jsonl" in names
    assert "history.jsonl" in names
    assert "vectors/" not in names  # no vector files were ever generated in seed

    assert manifest["schema_version"] == backup.SCHEMA_VERSION
    assert manifest["includes_history"] is True
    assert manifest["row_counts"]["entities"] == 2
    assert manifest["row_counts"]["statements"] == 2
    # The substrate emitted history events for every write above.
    assert manifest["row_counts"]["history_events"] > 0


def test_export_no_history_omits_history(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive, include_history=False)

    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
    assert "history.jsonl" not in names

    # manifest reflects the choice
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.extractfile("manifest.json")
        assert member is not None
        manifest = json.loads(member.read())
    assert manifest["includes_history"] is False


def test_export_documentation_uses_the_drafts_snapshot(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    drafts_path = src / "mycelium-drafts.db"
    with closing(drafts_store.connect(drafts_path)) as conn:
        drafts_store.migrate(conn)
        docs_store.migrate(conn)
        docs_store.upsert_document(
            conn, slug="login", title="Login", body="How to log in."
        )

    write_section = backup._write_section

    def write_meanwhile(section, conn, staging, row_counts):
        write_section(section, conn, staging, row_counts)
        if section.member == "drafts.jsonl":
            with closing(docs_store.connect(drafts_path)) as live:
                docs_store.upsert_document(
                    live, slug="sso", title="SSO", body="How to configure SSO."
                )

    monkeypatch.setattr(backup, "_write_section", write_meanwhile)
    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive, include_vectors=False)

    with closing(docs_store.connect(drafts_path)) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM generated_documents").fetchone()[0] == 2
        )
    with tarfile.open(archive) as tar:
        member = tar.extractfile("documentation.json")
        assert member is not None
        documents = json.loads(member.read())["tables"]["generated_documents"]
    assert [document["slug"] for document in documents] == ["login"]
    assert manifest["includes_drafts"] is True
    assert manifest["includes_documentation"] is True
    assert manifest["row_counts"]["generated_documents"] == 1


def test_vector_identity_sidecars_round_trip(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    for name in ("mycelium.vec", "mycelium-names.vec"):
        vector.Index.empty().save(src / name)
        (src / f"{name}.meta.json").write_text(
            '{"embedder": "ollama/nomic-embed-text/768"}\n', encoding="utf-8"
        )

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)
    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    for name in ("mycelium.vec", "mycelium-names.vec"):
        assert (dst / name).exists()
        assert (dst / f"{name}.meta.json").read_text(encoding="utf-8") == (
            '{"embedder": "ollama/nomic-embed-text/768"}\n'
        )


_MEDIA_ID = "med_000000000001"


def _seed_media_item(conn: sqlite3.Connection, data: bytes) -> BlobKey:
    at = "2026-08-01T00:00:00.000Z"
    key = BlobKey(_MEDIA_ID, hashlib.sha256(data).hexdigest())
    conn.execute(
        "INSERT INTO media_items (id, content_type, byte_size, sha256, "
        "content_updated_at, origin, created_at, updated_at) "
        "VALUES (?, 'image/png', ?, ?, ?, 'uploaded', ?, ?)",
        (key.media_id, len(data), key.sha256, at, at, at),
    )
    conn.commit()
    return key


def _seed_media(data_dir: Path) -> BlobKey:
    with closing(media_store.connect(data_dir / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        key = _seed_media_item(conn, media_samples.png())
    media_bytes.configured(data_dir).put(key, media_samples.png())
    return key


def test_verify_backup_cli_ignores_instance_and_bucket(tmp_path, monkeypatch, capsys):
    import sys

    from mycelium import __main__

    src = tmp_path / "source"
    src.mkdir()
    _seed_substrate(src)
    _seed_media(src)
    archive = tmp_path / "snapshot.tar.gz"
    manifest = backup.export_substrate(src, archive)
    untouched = tmp_path / "configured-instance"
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(untouched))
    monkeypatch.setenv(media_bytes.STORE_VARIABLE, "s3://unused-bucket")
    monkeypatch.setattr(
        media_bytes, "_s3_client", lambda *args: pytest.fail("contacted S3")
    )
    monkeypatch.setattr(sys, "argv", ["mycelium", "verify-backup", str(archive)])
    __main__.main()
    report = capsys.readouterr().out
    assert f"{sum(manifest['row_counts'].values())} rows" in report
    assert "1 media file" in report
    assert not untouched.exists()

    def trim_history(staging):
        path = staging / "history.jsonl"
        path.write_text("".join(path.read_text().splitlines(keepends=True)[1:]))

    _rewrite_archive(archive, trim_history)
    with pytest.raises(SystemExit, match=r"history_events: expected .* rows, restored"):
        __main__.main()
    assert not untouched.exists()


def test_verify_backup_distinguishes_omitted_and_missing_media(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snapshot.tar.gz"
    backup.export_substrate(
        src, archive, include_media=False, include_history=False, include_vectors=False
    )
    assert backup.verify_backup(archive).media is None

    backup.export_substrate(src, archive)
    _rewrite_archive(
        archive, lambda root: (root / "media" / key.media_id / key.sha256).unlink()
    )
    with pytest.raises(
        backup.ArchiveRefused, match=f"missing restored bytes for media {key.media_id}"
    ):
        backup.verify_backup(archive)
    _rewrite_archive(archive, lambda root: (root / "media.jsonl").unlink())
    with pytest.raises(backup.ArchiveRefused, match=r"media\.jsonl is missing"):
        backup.verify_backup(archive)


def test_verify_backup_checks_bytes_after_restore(tmp_path, monkeypatch):
    src = tmp_path / "source"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snapshot.tar.gz"
    backup.export_substrate(src, archive)
    put = media_bytes.DirectoryBlobs.put
    monkeypatch.setattr(
        media_bytes.DirectoryBlobs,
        "put",
        lambda self, key, data: put(self, key, bytes(len(data))),
    )
    with pytest.raises(
        backup.ArchiveRefused,
        match=f"{key.media_id} has the wrong size or content hash",
    ):
        backup.verify_backup(archive)


def _restored_media(data_dir: Path, key: BlobKey) -> tuple[int, bytes | None]:
    with closing(media_store.connect(data_dir / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        (items,) = conn.execute("SELECT COUNT(*) FROM media_items").fetchone()
    return items, media_bytes.read(media_bytes.configured(data_dir), key)


@pytest.mark.parametrize("include_media", [True, False])
def test_media_round_trips_unless_left_out(tmp_path, include_media):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snap.tar.gz"

    manifest = backup.export_substrate(src, archive, include_media=include_media)
    backup.import_substrate(archive, tmp_path / "dst")

    assert manifest[backup.MEDIA_FLAG] is include_media
    assert _restored_media(tmp_path / "dst", key) == (
        (1, media_samples.png()) if include_media else (0, None)
    )


def test_media_replaced_while_the_export_runs_refuses_the_archive(
    tmp_path, monkeypatch
):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    write_section = backup._write_section

    def write_then_replace(section, *rest):
        write_section(section, *rest)
        if section.manifest_flag == backup.MEDIA_FLAG:
            with closing(sqlite3.connect(src / media_store.DB_NAME)) as live:
                live.execute("UPDATE media_items SET sha256 = ?", ("0" * 64,))
                live.commit()
            media_bytes.configured(src).remove(key)

    monkeypatch.setattr(backup, "_write_section", write_then_replace)

    with pytest.raises(ValueError, match="while the export ran"):
        backup.export_substrate(src, tmp_path / "snap.tar.gz")


def _rewrite_archive(archive: Path, change: Callable[[Path], None]) -> None:
    with tempfile.TemporaryDirectory() as staging_str:
        staging = Path(staging_str)
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(staging, filter="data")
        change(staging)
        with tarfile.open(archive, "w:gz") as tar:
            for item in sorted(staging.rglob("*")):
                if item.is_file():
                    tar.add(item, arcname=str(item.relative_to(staging)))


@pytest.mark.parametrize("damaged", [False, True])
def test_an_archive_with_bytes_inside_media_jsonl_restores_them(tmp_path, damaged):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    held = b"damaged" if damaged else media_samples.png()

    def as_an_earlier_build_wrote_it(staging: Path) -> None:
        shutil.rmtree(staging / "media")
        record = {
            "_kind": "media_blobs",
            "media_id": key.media_id,
            "data": {"$b64": base64.b64encode(held).decode()},
        }
        with (staging / "media.jsonl").open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record) + "\n")

    _rewrite_archive(archive, as_an_earlier_build_wrote_it)
    backup.import_substrate(archive, tmp_path / "dst")

    assert _restored_media(tmp_path / "dst", key) == (
        1,
        None if damaged else media_samples.png(),
    )


def test_media_bytes_that_do_not_match_their_hash_refuse_the_restore(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)
    _rewrite_archive(
        archive,
        lambda staging: (staging / "media" / key.media_id / key.sha256).write_bytes(
            b"other bytes"
        ),
    )

    with pytest.raises(ValueError, match="do not match"):
        backup.import_substrate(archive, tmp_path / "dst")

    assert not (tmp_path / "dst" / "mycelium.db").exists()


def test_a_refused_forced_restore_leaves_the_target_media_database_as_it_was(
    tmp_path,
):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)
    _rewrite_archive(
        archive,
        lambda staging: (staging / "media" / key.media_id / key.sha256).write_bytes(
            b"other bytes"
        ),
    )
    dst = tmp_path / "dst"
    dst.mkdir()
    _seed_substrate(dst)
    _seed_media(dst)
    for name in ("mycelium.db", media_store.DB_NAME):
        _leave_wal_mode(dst / name)
    before = {path.name: path.read_bytes() for path in dst.glob("*.db*")}

    with pytest.raises(ValueError, match="do not match"):
        backup.import_substrate(archive, dst, force=True)

    assert {path.name: path.read_bytes() for path in dst.glob("*.db*")} == before


def test_bytes_that_no_longer_match_their_hash_are_left_out_of_the_archive(
    tmp_path, caplog
):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    key = _seed_media(src)
    media_bytes.configured(src).put(key, b"damaged")
    archive = tmp_path / "snap.tar.gz"

    backup.export_substrate(src, archive)
    backup.import_substrate(archive, tmp_path / "dst")

    assert _restored_media(tmp_path / "dst", key) == (1, None)
    assert key.media_id in caplog.text


def test_export_refuses_while_bytes_still_wait_in_the_media_database(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    with closing(media_store.connect(src / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        key = _seed_media_item(conn, media_samples.png())
        media_samples.legacy_bytes_table(conn, {key.media_id: media_samples.png()})

    with pytest.raises(ValueError, match="Start the instance once"):
        backup.export_substrate(src, tmp_path / "snap.tar.gz")


def test_a_forced_restore_without_media_keeps_the_media_already_there(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive, include_media=False)
    dst = tmp_path / "dst"
    dst.mkdir()
    _seed_substrate(dst)
    key = _seed_media(dst)

    backup.import_substrate(archive, dst, force=True)

    assert _restored_media(dst, key) == (1, media_samples.png())


def test_a_restore_refuses_a_byte_store_other_than_the_targets(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_media(src)
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)
    dst = tmp_path / "dst"
    dst.mkdir()
    _seed_substrate(dst)
    with closing(media_store.connect(dst / media_store.DB_NAME)) as conn:
        media_store.migrate(conn)
        media_store.check_store(conn, media_bytes.MemoryBlobs(), record=True)

    with pytest.raises(media_store.StoreMismatch):
        backup.import_substrate(archive, dst, force=True)

    assert (dst / "mycelium.db").exists()


# --- import -----------------------------------------------------------------


def test_round_trip_preserves_relational_data(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    ids = _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    # Same row counts on every table the seed populated.
    for table in (
        "entities",
        "names",
        "statements",
        "statement_mentions",
        "statement_links",
        "entity_links",
    ):
        assert _row_count(dst, table) == _row_count(src, table), table

    # Specific records survive with their ids and audit columns intact.
    conn = store.connect(dst / "mycelium.db")
    row = conn.execute(
        "SELECT * FROM statements WHERE id = ?", (ids["statements"][0],)
    ).fetchone()
    assert row["text"] == "user authenticates"
    assert row["created_by"] == "alice"
    assert row["updated_by"] == "bob"
    assert row["created_at"] is not None
    assert row["updated_at"] is not None
    conn.close()


def test_round_trip_preserves_ontology_config(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    conn = store.connect(src / "mycelium.db")
    store.migrate(conn)
    store.set_actor("curator")
    with store.transaction(conn):
        store.upsert_statement_kind_glossary(
            conn, "event", "edited description", "edited when"
        )
        store.upsert_statement_link_type_glossary(
            conn, "triggers", "edited statement link description"
        )
        store.upsert_entity_link_type_glossary(
            conn, "contains", "edited entity link description"
        )
        store.upsert_link_type_alias(
            conn, "curator-link", "moves toward", direction="forward"
        )
        store.upsert_link_type_alias(
            conn, "curator-link", "comes from", direction="reverse"
        )
        assert store.delete_link_type_alias(conn, "contains", "includes") is True
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive)
    config_tables = (
        "statement_kind_glossary",
        "statement_link_type_glossary",
        "entity_link_type_glossary",
        "link_type_aliases",
    )
    assert all(table in manifest["row_counts"] for table in config_tables)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    conn = store.connect(dst / "mycelium.db")
    try:
        statement_kind = conn.execute(
            "SELECT description, when_to_use FROM statement_kind_glossary "
            "WHERE kind = 'event'"
        ).fetchone()
        assert dict(statement_kind) == {
            "description": "edited description",
            "when_to_use": "edited when",
        }
        statement_link = conn.execute(
            "SELECT description FROM statement_link_type_glossary "
            "WHERE link_type = 'triggers'"
        ).fetchone()
        assert statement_link["description"] == "edited statement link description"
        entity_link = conn.execute(
            "SELECT description FROM entity_link_type_glossary "
            "WHERE link_type = 'contains'"
        ).fetchone()
        assert entity_link["description"] == "edited entity link description"

        alias_rows = conn.execute(
            "SELECT alias, direction FROM link_type_aliases "
            "WHERE link_type = 'curator-link' ORDER BY alias"
        ).fetchall()
        assert [(row["alias"], row["direction"]) for row in alias_rows] == [
            ("comes from", "reverse"),
            ("moves toward", "forward"),
        ]
        deleted_alias = conn.execute(
            "SELECT 1 FROM link_type_aliases "
            "WHERE link_type = 'contains' AND alias = 'includes'"
        ).fetchone()
        assert deleted_alias is None
    finally:
        conn.close()

    assert _row_count(dst, "link_type_aliases") == _row_count(src, "link_type_aliases")


def test_import_refuses_alias_record_without_direction(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    conn = store.connect(src / "mycelium.db")
    store.migrate(conn)
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _remove_direction(work: Path) -> None:
        data_path = work / "data.jsonl"
        lines = data_path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            record = json.loads(line)
            if record["_kind"] == "link_type_alias":
                del record["direction"]
                lines[index] = json.dumps(record)
                break
        else:
            raise AssertionError("export contains no link_type_alias record")
        data_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tampered = _repack(
        archive, tmp_path / "work", tmp_path / "tampered.tar.gz", _remove_direction
    )

    with pytest.raises(ValueError, match="direction"):
        backup.import_substrate(tampered, tmp_path / "dst")


def test_round_trip_restores_emptied_config_table(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    conn = store.connect(src / "mycelium.db")
    store.migrate(conn)
    with store.transaction(conn):
        conn.execute("DELETE FROM entity_link_type_glossary")
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive)
    assert manifest["row_counts"]["entity_link_type_glossary"] == 0

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    assert _row_count(dst, "entity_link_type_glossary") == 0
    conn = store.connect(dst / "mycelium.db")
    store.migrate(conn)
    conn.close()
    assert _row_count(dst, "entity_link_type_glossary") == 0


def test_import_survives_manifest_stripped_of_config_row_counts(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    conn = store.connect(src / "mycelium.db")
    store.migrate(conn)
    with store.transaction(conn):
        store.upsert_statement_kind_glossary(
            conn, "event", "stripped manifest description", None
        )
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)
    config_tables = (
        "statement_kind_glossary",
        "statement_link_type_glossary",
        "entity_link_type_glossary",
        "link_type_aliases",
    )

    def _strip_config_row_counts(work: Path) -> None:
        manifest_path = work / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for table in config_tables:
            del manifest["row_counts"][table]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    stripped_archive = _repack(
        archive,
        tmp_path / "work",
        tmp_path / "stripped.tar.gz",
        _strip_config_row_counts,
    )
    dst = tmp_path / "dst"
    backup.import_substrate(stripped_archive, dst)

    conn = store.connect(dst / "mycelium.db")
    try:
        row = store.get_statement_kind_glossary(conn, "event")
        assert row["description"] == "stripped manifest description"
        assert _row_count(dst, "link_type_aliases") == _row_count(
            src, "link_type_aliases"
        )
    finally:
        conn.close()


def test_round_trip_preserves_history(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    assert _row_count(dst, "history_events", history=True) == _row_count(
        src, "history_events", history=True
    )


def test_import_refuses_existing_data_dir(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    # First import succeeds.
    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    # Second one refuses without --force.
    with pytest.raises(FileExistsError):
        backup.import_substrate(archive, dst)


def test_import_force_clobbers_with_safety_snapshot(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    # Populate dst with substrate A, then restore over it with substrate B.
    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    # Now mutate dst so the safety snapshot has different content from src.
    conn = store.connect(dst / "mycelium.db", history_path=dst / "mycelium-history.db")
    store.set_actor("carol")
    store.create_statement(conn, "event", "extra row that only dst has")
    conn.close()

    # Force-restore the original archive.
    backup.import_substrate(archive, dst, force=True)

    # A safety snapshot landed next to dst.
    snapshots = list(dst.parent.glob(f"{dst.name}.before-restore.*.tar.gz"))
    assert len(snapshots) == 1

    # And dst now matches the archive again (the extra row is gone).
    n = _row_count(dst, "statements")
    assert n == _row_count(src, "statements")


def test_import_round_trip_with_no_history(tmp_path):
    """When the archive carries no history, the destination has no
    history table populated, but the rest restores fine."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive, include_history=False)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    # No history file was written.
    assert not (dst / "mycelium-history.db").exists()
    # But relational data is intact.
    assert _row_count(dst, "statements") == _row_count(src, "statements")


def test_import_rejects_newer_schema_version(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _claim_newer_version(work: Path) -> None:
        manifest_path = work / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["schema_version"] = 999
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    tampered = _repack(
        archive,
        tmp_path / "work",
        tmp_path / "tampered.tar.gz",
        _claim_newer_version,
    )

    dst = tmp_path / "dst"
    with pytest.raises(
        ValueError,
        match=rf"schema_version 999.*schema_version {backup.SCHEMA_VERSION}.*too old",
    ):
        backup.import_substrate(tampered, dst)


def test_import_rejects_non_object_manifest(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _write_array_manifest(work: Path) -> None:
        (work / "manifest.json").write_text(json.dumps([]), encoding="utf-8")

    tampered = _repack(
        archive,
        tmp_path / "work",
        tmp_path / "tampered.tar.gz",
        _write_array_manifest,
    )

    with pytest.raises(ValueError, match="manifest"):
        backup.import_substrate(tampered, tmp_path / "dst")


@pytest.mark.parametrize(
    "invalid_schema_version", [str(backup.SCHEMA_VERSION), True, None]
)
def test_import_rejects_invalid_schema_version(tmp_path, invalid_schema_version):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _set_invalid_version(work: Path) -> None:
        manifest_path = work / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if invalid_schema_version is None:
            del manifest["schema_version"]
        else:
            manifest["schema_version"] = invalid_schema_version
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    tampered = _repack(
        archive,
        tmp_path / "work",
        tmp_path / "tampered.tar.gz",
        _set_invalid_version,
    )

    with pytest.raises(ValueError, match=r"schema_version .*unsupported"):
        backup.import_substrate(tampered, tmp_path / "dst")


# --- tampered archives ------------------------------------------------------

# A record's column names reach the INSERT as statement text, where a bound
# parameter cannot go. Each shape is a different way a name that is not a
# column of the destination table can matter: rewriting the statement,
# reaching for a second one, naming something that simply is not there, and
# the two SQLite would accept as `id` even though no export ever wrote them.
_HOSTILE_ENTITY_ROWS = [
    pytest.param(
        {
            "id) SELECT ? WHERE ? OR 1=1 --": "ent_injected_by_archive",
            "description": "smuggled",
        },
        "id) SELECT ? WHERE ? OR 1=1 --",
        id="statement-splitting",
    ),
    pytest.param(
        {
            "id) VALUES ('ent_injected_by_archive'); "
            "ATTACH DATABASE 'evil.db' AS evil --": "smuggled",
        },
        "ATTACH DATABASE",
        id="attach-attempt",
    ),
    pytest.param(
        {"id": "ent_injected_by_archive", "nickname": "smuggled"},
        "nickname",
        id="unknown-but-innocent",
    ),
    pytest.param(
        {"ID": "ent_injected_by_archive"},
        "ID",
        id="case-differing",
    ),
    pytest.param(
        {" id": "ent_injected_by_archive"},
        " id",
        id="space-padded",
    ),
]

_HOSTILE_HISTORY_ROWS = [
    pytest.param(
        {
            "at, op, target_kind, target_id) "
            "SELECT ?, 'inject', 'entity', ? --": "2026-01-01T00:00:00Z",
            "actor": "ent_injected_by_archive",
        },
        "SELECT ?, 'inject'",
        id="statement-splitting",
    ),
    pytest.param(
        {"event_id": 9001, "nickname": "smuggled"},
        "nickname",
        id="unknown-but-innocent",
    ),
]


def _tampered_archive(tmp_path, src, kind: str, member: str, row: dict) -> Path:
    """Export `src`, splice one hostile record into `member`, repack."""
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _smuggle(work: Path) -> None:
        with (work / member).open("a", encoding="utf-8") as fp:
            fp.write(json.dumps({"_kind": kind, **row}) + "\n")

    return _repack(archive, tmp_path / "work", tmp_path / "tampered.tar.gz", _smuggle)


@pytest.mark.parametrize("row,offender", _HOSTILE_ENTITY_ROWS)
def test_import_refuses_substrate_columns_the_table_does_not_have(
    tmp_path, row, offender
):
    """A restore treats the archive as data: a record naming a column
    `entities` does not have is refused before the statement is built and
    before the restore creates anything in the target."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    tampered = _tampered_archive(tmp_path, src, "entity", "data.jsonl", row)

    dst = tmp_path / "dst"
    with pytest.raises(ValueError) as excinfo:
        backup.import_substrate(tampered, dst)

    message = str(excinfo.value)
    assert "entities" in message  # names the destination table
    assert offender in message  # and the column it would not accept

    assert not dst.exists()


@pytest.mark.parametrize("row,offender", _HOSTILE_HISTORY_ROWS)
def test_import_refuses_history_columns_the_table_does_not_have(
    tmp_path, row, offender
):
    """Same posture on the audit log, which is checked with the substrate."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    tampered = _tampered_archive(tmp_path, src, "history_event", "history.jsonl", row)

    dst = tmp_path / "dst"
    with pytest.raises(ValueError) as excinfo:
        backup.import_substrate(tampered, dst)

    message = str(excinfo.value)
    assert "history_events" in message
    assert offender in message

    assert not dst.exists()


# --- prompt texts -----------------------------------------------------------


def test_export_archives_every_prompt_text_version(tmp_path):
    """The store is append-only and the archive keeps it that way: five
    rows in, five rows out — superseded versions and the tombstone
    included, not one current row per name."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive)

    with tarfile.open(archive, "r:gz") as tar:
        assert "prompts.jsonl" in set(tar.getnames())
    assert manifest["includes_prompts"] is True
    assert manifest["row_counts"]["prompt_texts"] == 5


def test_round_trip_preserves_prompt_text_history(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    # Row for row, column for column — ids and version numbers included.
    before = [dict(r) for r in _prompt_rows(src)]
    after = [dict(r) for r in _prompt_rows(dst)]
    assert after == before

    conn = prompt_store.connect(dst / backup.PROMPTS_DB_NAME)
    try:
        # The edit is what the instance reads, not the seed it shipped with.
        assert prompt_store.latest(conn, "doctrine", "ingest")["text"] == "sharper edit"
        # A retired name stays retired: the tombstone rode along.
        assert prompt_store.latest(conn, "guidelines", "tutorial") is None
        assert [
            r["deleted"] for r in prompt_store.history(conn, "guidelines", "tutorial")
        ] == [1, 0]
    finally:
        conn.close()


def test_export_without_a_prompts_db_carries_no_prompts_section(tmp_path):
    """An instance that never wrote a prompt text — or an archive made
    before they existed — exports and imports as it always did."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)

    archive = tmp_path / "snap.tar.gz"
    manifest = backup.export_substrate(src, archive)

    with tarfile.open(archive, "r:gz") as tar:
        assert "prompts.jsonl" not in set(tar.getnames())
    assert manifest["includes_prompts"] is False
    assert "prompt_texts" not in manifest["row_counts"]

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)
    from mycelium import draft_review_settings, prompt_store

    settings_conn = prompt_store.connect(dst / backup.PROMPTS_DB_NAME)
    try:
        assert draft_review_settings.load_controls(settings_conn).mode == "off"
    finally:
        settings_conn.close()
    assert _row_count(dst, "statements") == _row_count(src, "statements")


def test_export_refuses_unreadable_instance_configuration(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    (src / backup.PROMPTS_DB_NAME).write_bytes(b"this is not a database")
    archive = tmp_path / "snap.tar.gz"
    with pytest.raises(sqlite3.DatabaseError):
        backup.export_substrate(src, archive)
    assert not archive.exists()


def test_export_survives_a_prompt_row_json_cannot_hold(tmp_path, caplog):
    """The other way a prompts DB reads badly: SQLite hands back a BLOB
    where text belongs. The archive loses its prompts section, not the
    backup — scheduled backups and the pre-restore safety snapshot both
    come through here."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    conn = prompt_store.connect(src / backup.PROMPTS_DB_NAME)
    conn.execute(
        "INSERT INTO prompt_texts "
        "  (id, type, name, text, deleted, version, created_at) "
        "VALUES ('ptx_blob', 'doctrine', 'blob', ?, 0, 1, '2026-01-01T00:00:00Z')",
        (b"\x00\x01raw bytes",),
    )
    conn.close()

    archive = tmp_path / "snap.tar.gz"
    with caplog.at_level(logging.WARNING, logger="mycelium.backup"):
        manifest = backup.export_substrate(src, archive)

    assert manifest["includes_prompts"] is False
    assert any("prompt texts" in r.getMessage() for r in caplog.records)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)
    assert _row_count(dst, "statements") == _row_count(src, "statements")


def test_import_survives_an_unreadable_prompts_section(tmp_path, caplog):
    """Same posture on the way back in, and all-or-nothing: a damaged
    section leaves an empty store — which startup re-seeds — rather than a
    half-restored history or a failed restore."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    def _truncate_mid_history(work: Path) -> None:
        lines = (work / "prompts.jsonl").read_text(encoding="utf-8").splitlines()
        lines[2] = "{ this is not json"
        (work / "prompts.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    damaged = _repack(
        archive, tmp_path / "work", tmp_path / "damaged.tar.gz", _truncate_mid_history
    )

    dst = tmp_path / "dst"
    with caplog.at_level(logging.WARNING, logger="mycelium.backup"):
        backup.import_substrate(damaged, dst)

    assert any("prompt texts" in r.getMessage() for r in caplog.records)
    assert _prompt_rows(dst) == []  # rolled back, not partially applied
    assert _row_count(dst, "statements") == _row_count(src, "statements")


_HOSTILE_PROMPT_ROWS = [
    pytest.param(
        {"id, type) SELECT ?, ? --": "ptx_injected_by_archive", "x": "doctrine"},
        "id, type) SELECT ?, ? --",
        id="statement-splitting",
    ),
    pytest.param(
        {
            "id) VALUES ('ptx_injected_by_archive'); "
            "ATTACH DATABASE 'evil.db' AS evil --": "smuggled",
        },
        "ATTACH DATABASE",
        id="attach-attempt",
    ),
    pytest.param(
        {"id": "ptx_injected_by_archive", "nickname": "smuggled"},
        "nickname",
        id="unknown-but-innocent",
    ),
    pytest.param({"ID": "ptx_injected_by_archive"}, "ID", id="case-differing"),
    pytest.param({" id": "ptx_injected_by_archive"}, " id", id="space-padded"),
]


@pytest.mark.parametrize("row,offender", _HOSTILE_PROMPT_ROWS)
def test_import_refuses_prompt_columns_the_table_does_not_have(
    tmp_path, caplog, row, offender
):
    """A row's column names reach the INSERT as text, so an archive that
    names something other than a `prompt_texts` column — a tampered one
    smuggling SQL, say — is refused before the statement is built, and the
    restore degrades to an empty store like any other damaged section."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    tampered = _tampered_archive(tmp_path, src, "prompt_text", "prompts.jsonl", row)

    dst = tmp_path / "dst"
    with caplog.at_level(logging.WARNING, logger="mycelium.backup"):
        backup.import_substrate(tampered, dst)

    assert any("prompt texts" in r.getMessage() for r in caplog.records)
    # Refused for naming the column, not for whatever SQLite would have made
    # of it: the logged cause names the table and the offending column.
    assert "prompt_texts" in caplog.text
    assert offender in caplog.text
    assert _prompt_rows(dst) == []
    assert _row_count(dst, "statements") == _row_count(src, "statements")


def test_import_refuses_a_data_dir_holding_only_prompt_texts(tmp_path):
    """Steering texts left behind by a wiped substrate are still an
    instance. Restoring into them would merge two instances' configuration,
    so it takes the same --force as any other clobber, and the force starts
    the prompts from empty rather than on top."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    dst = tmp_path / "dst"
    dst.mkdir()
    conn = prompt_store.connect(dst / backup.PROMPTS_DB_NAME)
    prompt_store.migrate(conn)
    prompt_store.save(conn, type="doctrine", name="ingest", text="another instance")
    conn.close()

    with pytest.raises(FileExistsError):
        backup.import_substrate(archive, dst)

    backup.import_substrate(archive, dst, force=True)

    assert [dict(r) for r in _prompt_rows(dst)] == [dict(r) for r in _prompt_rows(src)]
    # No substrate was there to snapshot, so the force left no safety net.
    assert list(dst.parent.glob(f"{dst.name}.before-restore.*.tar.gz")) == []


def test_force_restore_replaces_prompt_texts(tmp_path):
    """A restore makes the data dir be the archive: the destination's own
    steering texts go, and the safety snapshot is where they went."""
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    _seed_prompts(src)

    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)

    conn = prompt_store.connect(dst / backup.PROMPTS_DB_NAME)
    prompt_store.save(conn, type="doctrine", name="ingest", text="local drift")
    conn.close()

    backup.import_substrate(archive, dst, force=True)

    conn = prompt_store.connect(dst / backup.PROMPTS_DB_NAME)
    try:
        assert prompt_store.latest(conn, "doctrine", "ingest")["text"] == "sharper edit"
        assert len(prompt_store.history(conn, "doctrine", "ingest")) == 3
    finally:
        conn.close()

    # The drifted version is not lost — it is in the pre-restore snapshot.
    (snapshot,) = list(dst.parent.glob(f"{dst.name}.before-restore.*.tar.gz"))
    recovered = tmp_path / "recovered"
    backup.import_substrate(snapshot, recovered)
    conn = prompt_store.connect(recovered / backup.PROMPTS_DB_NAME)
    try:
        assert prompt_store.latest(conn, "doctrine", "ingest")["text"] == "local drift"
    finally:
        conn.close()


def test_historical_mention_approval_survives_archive_and_recompute(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    conn = store.connect(src / "mycelium.db")
    store.migrate(conn)
    eid = store.create_entity(conn, "authentication")
    store.create_name(conn, "Single sign-on", eid)
    nid = store.create_name(conn, "SSO", eid)
    sid = store.create_statement(conn, "state", "SSO is enabled")
    conn.execute(
        "INSERT INTO pending_mentions (statement_id, name_id, created_at, approved_at, approved_by) "
        "VALUES (?, ?, '2026-08-01', '2026-08-01', 'curator')",
        (sid, nid),
    )
    conn.commit()
    conn.close()
    archive = tmp_path / "archive.tar.gz"
    backup.export_substrate(src, archive)
    dst = tmp_path / "dst"
    backup.import_substrate(archive, dst)
    conn = store.connect(dst / "mycelium.db")
    try:
        store.derive_mentions(conn, sid, "SSO is enabled", store.build_name_index(conn))
        assert [r["name"] for r in store.get_mentions(conn, sid)] == ["SSO"]
        assert (
            conn.execute(
                "SELECT name_id FROM pending_mentions WHERE approved_at IS NOT NULL"
            ).fetchone()["name_id"]
            == nid
        )
    finally:
        conn.close()


def test_import_refuses_an_archive_below_the_floor_before_a_forced_restore(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    archive = tmp_path / "snapshot.tar.gz"
    backup.export_substrate(src, archive)

    def predate_the_floor(work: Path) -> None:
        path = work / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["schema_version"] = migrations.FLOOR_VERSION - 1
        path.write_text(json.dumps(manifest))

    archive = _repack(
        archive, tmp_path / "work", tmp_path / "old.tar.gz", predate_the_floor
    )
    dst = tmp_path / "existing"
    dst.mkdir()
    _seed_substrate(dst)
    before = {path.name: path.read_bytes() for path in dst.iterdir() if path.is_file()}

    with pytest.raises(migrations.BelowUpgradeFloor) as refusal:
        backup.import_substrate(archive, dst, force=True)

    assert f"Restore it on {migrations.FLOOR_RELEASE}, export it again" in str(
        refusal.value
    )
    after = {path.name: path.read_bytes() for path in dst.iterdir() if path.is_file()}
    assert after == before
    assert not list(tmp_path.glob("existing.before-restore.*"))


def test_export_refuses_a_substrate_below_the_floor(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    with closing(sqlite3.connect(src / "mycelium.db")) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA user_version = {migrations.FLOOR_VERSION - 1}")
    before = {path.name: path.read_bytes() for path in src.iterdir()}
    archive = tmp_path / "snapshot.tar.gz"

    with pytest.raises(migrations.BelowUpgradeFloor):
        backup.export_substrate(src, archive)

    assert not archive.exists()
    assert {path.name: path.read_bytes() for path in src.iterdir()} == before


def _leave_wal_mode(path: Path) -> None:
    """So that reading the database leaves no file beside it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")


def _hand_built_archive(path: Path, records: list[object]) -> Path:
    work = path.parent / f"{path.name}.work"
    work.mkdir()
    (work / "manifest.json").write_text(
        json.dumps({"schema_version": migrations.FLOOR_VERSION, "row_counts": {}})
    )
    (work / "data.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    with tarfile.open(path, "w:gz") as tar:
        for item in sorted(work.iterdir()):
            tar.add(item, arcname=item.name)
    return path


_STATEMENT = {"_kind": "statement", "id": "stm_a", "kind": "event", "text": "A."}


@pytest.mark.parametrize(
    "records",
    [
        # A column v14 removed, as an instance that never finished a start on
        # the floor release still exports it.
        [
            _STATEMENT,
            {
                "_kind": "when_node",
                "node_id": 1,
                "link_id": 1,
                "op": "and",
                "child_index": 0,
                "link_kind": "statement",
            },
        ],
        [{"_kind": "statement", "id": "stm_a", "text": "No kind."}],
        [_STATEMENT, []],
        [_STATEMENT | {"_kind": ["statement"]}],
    ],
    ids=[
        "unexpected_column",
        "missing_required_value",
        "not_an_object",
        "kind_not_a_name",
    ],
)
@pytest.mark.parametrize("force", [False, True])
def test_import_refuses_substrate_data_it_cannot_load_before_touching_the_target(
    tmp_path, records, force
):
    archive = _hand_built_archive(tmp_path / "old-shape.tar.gz", records)
    dst = tmp_path / "existing"
    dst.mkdir()
    if force:
        _seed_substrate(dst)
        _leave_wal_mode(dst / "mycelium.db")
    before = {path.name: path.read_bytes() for path in dst.iterdir()}

    with pytest.raises(backup.ArchiveRefused) as refusal:
        backup.import_substrate(archive, dst, force=force)

    assert (
        f"Start that instance once on {migrations.FLOOR_RELEASE} until it is "
        "ready, export it again" in str(refusal.value)
    )
    assert {path.name: path.read_bytes() for path in dst.iterdir()} == before
    assert not list(tmp_path.glob("existing.before-restore.*"))


def test_restore_fails_a_review_an_earlier_budget_paused(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    with closing(drafts_store.connect(src / "mycelium-drafts.db")) as conn:
        drafts_store.migrate(conn)
        draft_id = drafts_store.create_draft(conn, created_by="a", session_id=None)
        run = draft_review_store.new(draft_id, "review-only", 0)
        run.finished_at = run.started_at
        body = run.model_dump_json().replace('"status":"running"', '"status":"paused"')
        conn.execute(
            "INSERT INTO draft_review_runs(id, draft_id, status, body_json) "
            "VALUES (?, ?, 'paused', ?)",
            (run.run_id, draft_id, body),
        )
        conn.execute("UPDATE drafts SET review_assessment_json = ?", (body,))
        conn.commit()
    archive = tmp_path / "snap.tar.gz"
    backup.export_substrate(src, archive)

    backup.import_substrate(archive, tmp_path / "dst")

    with closing(drafts_store.connect(tmp_path / "dst" / "mycelium-drafts.db")) as conn:
        assert draft_review_store.get(conn, run.run_id).status == "failed"
        assert draft_review_store.latest(conn, draft_id).status == "failed"


@pytest.mark.parametrize(
    "table,row",
    [
        (
            "users",
            {
                "id": "u9",
                "type": "human",
                "name": "Eve",
                "role": "asker",
                "created_at": "2026-08-01T00:00:00Z",
            },
        ),
        ("mcp_tokens", {"id": "t9", "user_id": "u9", "name": "x", "scope": "owner"}),
        (
            "invites",
            {
                "id": "i9",
                "email": "eve@example.com",
                "role": "asker",
                "token": "t",
                "created_at": "2026-08-01T00:00:00Z",
            },
        ),
    ],
)
def test_import_refuses_a_role_this_build_does_not_have(tmp_path, table, row):
    src = tmp_path / "src"
    src.mkdir()
    _seed_substrate(src)
    with closing(auth_store.connect(src / "mycelium-auth.db")) as conn:
        auth_store.migrate(conn)
    tampered = _tampered_archive(tmp_path, src, table, "auth.jsonl", row)

    dst = tmp_path / "dst"
    with pytest.raises(backup.ArchiveRefused, match=r"auth\.jsonl names a role"):
        backup.import_substrate(tampered, dst)

    assert not dst.exists()
