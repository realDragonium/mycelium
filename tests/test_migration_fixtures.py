"""Every schema and archive shipped since the upgrade floor carries forward.

Each directory in `migration_fixtures/` is a populated instance captured from
a build at or above `migrations.FLOOR_VERSION` by
`scripts/capture_migration_fixture.py`, plus an archive that build exported.
The current build starts on a copy of the instance exactly as a deploy would
(`server.init`), and the result must:

- reach the current substrate version with every database's schema equal to
  a fresh instance's, so a column added to a schema without a migration fails;
- keep every row it had, apart from rewrites declared in `REWRITES`;
- pass SQLite's integrity and foreign-key checks; and
- serve the captured statements through search and hydration.

The archive is restored into a fresh data directory — the path for a change
too awkward to migrate in place — and must keep every row the old build
archived and serve the same statements.

`test_newest_fixture_has_the_current_schema` keeps the set complete: change
any schema and it fails until a fixture of the new shape is captured, so the
shape the next migration starts from is always on hand.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

import instance_scenario
from mycelium import backup, embed, migrations, runtime, server, store


def _captured(fixture: Path) -> tuple[int, str]:
    meta = json.loads((fixture / "fixture.json").read_text(encoding="utf-8"))
    return meta["schema_version"], meta["captured_at"]


# Oldest first; one substrate version can have several fixtures when an
# auxiliary database changed shape under it.
FIXTURES = sorted(
    (p for p in (Path(__file__).parent / "migration_fixtures").iterdir() if p.is_dir()),
    key=_captured,
)

# (database, table) whose rows a migration deliberately rewrites or drops,
# with the reason. Rows elsewhere must survive the upgrade unchanged.
REWRITES: dict[tuple[str, str], str] = {
    ("mycelium-media.db", "media_blobs"): (
        "startup moves media bytes to the byte store, and an archive's bytes "
        "are restored there"
    ),
    ("mycelium-prompts.db", "draft_review_settings"): (
        "startup and restore save the review controls without the former "
        "`application_enabled` switch"
    ),
}


def _load(fixture: Path, data_dir: Path) -> None:
    data_dir.mkdir()
    for dump in fixture.glob("*.sql"):
        with closing(sqlite3.connect(data_dir / f"{dump.stem}.db")) as conn:
            conn.executescript(dump.read_text(encoding="utf-8"))
    if (fixture / "media").is_dir():
        shutil.copytree(fixture / "media", data_dir / "media")


def _start(data_dir: Path) -> None:
    runtime.ctx = None
    server.init(data_dir)


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [
        name
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _schema(path: Path) -> dict:
    """Columns, keys, indexes and triggers, independent of the DDL's history
    (ALTER TABLE appends columns and keeps the original statement text)."""
    with closing(sqlite3.connect(path)) as conn:
        tables = {}
        for table in _tables(conn):
            indexes = set()
            for _, name, unique, origin, partial in conn.execute(
                f"PRAGMA index_list({table})"
            ):
                columns = tuple(
                    r[2] for r in conn.execute(f"PRAGMA index_info({name})")
                )
                sql = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name = ?", (name,)
                ).fetchone()[0]
                indexes.add(
                    (unique, origin, partial, columns, " ".join((sql or "").split()))
                )
            table_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()[0]
            tables[table] = {
                "checks": _checks(table_sql),
                "columns": sorted(
                    tuple(row[1:])
                    for row in conn.execute(f"PRAGMA table_xinfo({table})")
                ),
                "foreign_keys": sorted(
                    tuple(row[2:])
                    for row in conn.execute(f"PRAGMA foreign_key_list({table})")
                ),
                "indexes": sorted(indexes),
            }
        triggers = sorted(
            " ".join(sql.split())
            for (sql,) in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger'"
            )
        )
    return {"tables": tables, "triggers": triggers}


def _checks(table_sql: str) -> list[str]:
    """Every CHECK expression in a CREATE TABLE statement, whitespace-
    normalized. Columns move when ALTER TABLE appends them, so the statement
    text cannot be compared whole; its constraints can."""
    checks = []
    upper = table_sql.upper()
    start = upper.find("CHECK")
    while start != -1:
        open_at = table_sql.index("(", start)
        depth, end = 0, open_at
        for end in range(open_at, len(table_sql)):
            depth += {"(": 1, ")": -1}.get(table_sql[end], 0)
            if depth == 0:
                break
        checks.append(" ".join(table_sql[open_at : end + 1].split()))
        start = upper.find("CHECK", end)
    return sorted(checks)


def _rows(path: Path) -> dict[str, list[dict]]:
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in _tables(conn)
        }


def _projected(rows: list[dict], columns: set[str]) -> Counter:
    return Counter(
        json.dumps({c: row[c] for c in sorted(columns)}, default=repr) for row in rows
    )


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(embed, "embed", instance_scenario.embed)
    monkeypatch.setenv("MYCELIUM_AUTH", "off")
    yield
    runtime.ctx = None


@pytest.fixture(scope="module")
def fresh_schema(tmp_path_factory) -> dict[str, dict]:
    data_dir = tmp_path_factory.mktemp("fresh")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(embed, "embed", instance_scenario.embed)
        mp.setenv("MYCELIUM_AUTH", "off")
        _start(data_dir)
        runtime.ctx = None
    return {db.name: _schema(db) for db in sorted(data_dir.glob("*.db"))}


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.name)
def test_fixture_upgrades_to_the_current_build(fixture, tmp_path, fresh_schema):
    data_dir = tmp_path / "data"
    _load(fixture, data_dir)
    before = {db.name: _rows(db) for db in data_dir.glob("*.db")}

    _start(data_dir)

    with closing(sqlite3.connect(data_dir / "mycelium.db")) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == migrations.CURRENT_VERSION
    assert {db.name: _schema(db) for db in sorted(data_dir.glob("*.db"))} == (
        fresh_schema
    ), "upgraded schema differs from a fresh instance's: a migration is missing"

    for db in sorted(data_dir.glob("*.db")):
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    _assert_rows_kept(before, data_dir)
    _assert_media_bytes_kept(before, data_dir)
    _assert_serves(before["mycelium.db"]["statements"])


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.name)
def test_fixture_archive_restores_into_a_fresh_instance(fixture, tmp_path):
    source = tmp_path / "source"
    _load(fixture, source)
    before = {db.name: _rows(db) for db in source.glob("*.db")}
    restored = tmp_path / "restored"

    manifest = backup.import_substrate(fixture / "export.tar.gz", restored)
    _start(restored)

    archived = set(manifest["row_counts"])
    _assert_rows_kept(
        {
            db: {t: rows for t, rows in tables.items() if t in archived}
            for db, tables in before.items()
        },
        restored,
    )
    _assert_media_bytes_kept(before, restored)
    _assert_serves(before["mycelium.db"]["statements"])


def _assert_rows_kept(before: dict[str, dict[str, list[dict]]], data_dir: Path) -> None:
    for db_name, tables in before.items():
        after = _rows(data_dir / db_name) if tables else {}
        for table, rows in tables.items():
            if (db_name, table) in REWRITES:
                continue
            assert table in after, f"{db_name}:{table} was dropped"
            with closing(sqlite3.connect(data_dir / db_name)) as conn:
                kept = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            columns = set(rows[0]) if rows else set()
            assert columns <= kept, (
                f"{db_name}:{table} lost columns {sorted(columns - kept)}"
            )
            missing = _projected(rows, columns) - _projected(after[table], columns)
            assert not missing, (
                f"{db_name}:{table} lost rows; if a migration rewrites them on "
                f"purpose, declare it in REWRITES: {missing}"
            )


def _assert_media_bytes_kept(
    before: dict[str, dict[str, list[dict]]], data_dir: Path
) -> None:
    """Every media item's bytes are in the byte store, wherever the captured
    build kept them."""
    for row in before.get("mycelium-media.db", {}).get("media_items", []):
        stored = data_dir / "media" / row["id"] / row["sha256"]
        assert hashlib.sha256(stored.read_bytes()).hexdigest() == row["sha256"]


def _assert_serves(statements: list[dict]) -> None:
    unnamed = store.substrate_connection().execute(
        "SELECT id FROM entities WHERE preferred_name_id IS NULL"
    )
    assert unnamed.fetchall() == []
    ids = {row["text"]: row["id"] for row in statements}
    hydrated = server.get_statements(list(ids.values()))
    assert hydrated["missing"] == []
    assert {s["id"]: s["text"] for s in hydrated["statements"]} == {
        i: t for t, i in ids.items()
    }
    for text, statement_id in ids.items():
        hits = server.search_statements(text, limit=1, name_boost=0.0)
        assert [hit["id"] for hit in hits] == [statement_id]


def test_an_instance_below_the_floor_is_refused_with_every_database_untouched(
    tmp_path,
):
    data_dir = tmp_path / "data"
    _load(FIXTURES[0], data_dir)
    with closing(sqlite3.connect(data_dir / "mycelium.db")) as conn:
        conn.execute(f"PRAGMA user_version = {migrations.FLOOR_VERSION - 1}")
    before = {path.name: path.read_bytes() for path in data_dir.iterdir()}

    with pytest.raises(migrations.BelowUpgradeFloor):
        _start(data_dir)

    assert {path.name: path.read_bytes() for path in data_dir.iterdir()} == before


def test_fixtures_cover_every_version_from_the_floor_to_the_current_one():
    versions = {_captured(f)[0] for f in FIXTURES}
    assert versions == set(
        range(migrations.FLOOR_VERSION, migrations.CURRENT_VERSION + 1)
    ), (
        "capture a fixture of the current build: "
        "uv run python scripts/capture_migration_fixture.py"
    )


def test_newest_fixture_has_the_current_schema(tmp_path, fresh_schema):
    data_dir = tmp_path / "data"
    _load(FIXTURES[-1], data_dir)
    assert {db.name: _schema(db) for db in sorted(data_dir.glob("*.db"))} == (
        fresh_schema
    ), (
        "the schema changed since the newest migration fixture; once the "
        "migration is written, capture the new shape with "
        "`uv run python scripts/capture_migration_fixture.py`"
    )
