"""Schema migration runner tests.

Covers: a new database is stamped current; the upgrade floor refuses an older
database without changing it; a pending migration runs once; a database from
a newer build is rejected.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from mycelium import migrations, store
from mycelium.store import glossary


def _user_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _objects(conn):
    return conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()


def test_new_db_is_stamped_current():
    conn = store.connect(":memory:")
    store.migrate(conn)
    assert _user_version(conn) == migrations.CURRENT_VERSION


def test_an_interrupted_first_migrate_leaves_neither_tables_nor_version(monkeypatch):
    def interrupted(*args: object) -> None:
        raise RuntimeError("interrupted")

    conn = store.connect(":memory:")
    monkeypatch.setattr(glossary, "seed_glossaries", interrupted)

    with pytest.raises(RuntimeError, match="interrupted"):
        store.migrate(conn)

    assert _user_version(conn) == 0
    assert _objects(conn) == []


def test_db_below_the_floor_is_refused_unchanged():
    conn = store.connect(":memory:")
    store.migrate(conn)
    conn.execute(f"PRAGMA user_version = {migrations.FLOOR_VERSION - 1}")
    conn.execute("DROP TABLE curation_claims")
    before = _objects(conn)

    with pytest.raises(migrations.BelowUpgradeFloor) as refusal:
        store.migrate(conn)

    assert f"schema version {migrations.FLOOR_VERSION - 1}" in str(refusal.value)
    assert f"Start the instance once on {migrations.FLOOR_RELEASE}" in str(
        refusal.value
    )
    assert _user_version(conn) == migrations.FLOOR_VERSION - 1
    assert _objects(conn) == before


def test_unversioned_db_holding_tables_is_refused_not_taken_for_new():
    conn = store.connect(":memory:")
    conn.execute("CREATE TABLE statements (id TEXT PRIMARY KEY, text TEXT)")
    before = _objects(conn)

    with pytest.raises(
        migrations.BelowUpgradeFloor, match="before schema versions were recorded"
    ):
        store.migrate(conn)

    assert _user_version(conn) == 0
    assert _objects(conn) == before


def test_pending_migration_runs_once_and_stamps_its_version(monkeypatch):
    target = migrations.CURRENT_VERSION + 1
    runs = []

    def _migration_v99_add_marker(conn: sqlite3.Connection) -> None:
        runs.append(_user_version(conn))
        conn.execute("CREATE TABLE marker (id INTEGER)")

    conn = store.connect(":memory:")
    store.migrate(conn)
    monkeypatch.setattr(migrations, "MIGRATIONS", [(target, _migration_v99_add_marker)])
    monkeypatch.setattr(migrations, "CURRENT_VERSION", target)

    store.migrate(conn)
    store.migrate(conn)

    assert runs == [target - 1]
    assert _user_version(conn) == target


def test_future_version_db_is_rejected():
    """A DB at a version newer than this build raises rather than
    silently running against an unknown-future schema."""
    conn = store.connect(":memory:")
    store.migrate(conn)
    conn.execute(f"PRAGMA user_version = {migrations.CURRENT_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer than this build"):
        store.migrate(conn)


def test_fresh_db_seeds_all_glossaries():
    conn = store.connect(":memory:")

    store.migrate(conn)

    assert store.get_statement_kind_glossary(conn, "event") is not None
    assert store.get_statement_link_type_glossary(conn, "contains") is not None
    assert store.get_entity_link_type_glossary(conn, "sub-type") is not None


def test_migrate_does_not_restore_deleted_glossary_rows():
    conn = store.connect(":memory:")
    store.migrate(conn)
    conn.execute("DELETE FROM statement_kind_glossary WHERE kind = 'event'")
    conn.execute(
        "DELETE FROM statement_link_type_glossary WHERE link_type = 'triggers'"
    )
    conn.execute("DELETE FROM entity_link_type_glossary WHERE link_type = 'uses'")

    store.migrate(conn)

    assert store.get_statement_kind_glossary(conn, "event") is None
    assert store.get_statement_link_type_glossary(conn, "triggers") is None
    assert store.get_entity_link_type_glossary(conn, "uses") is None
    assert store.get_statement_kind_glossary(conn, "state") is not None
    assert store.get_statement_link_type_glossary(conn, "contains") is not None
    assert store.get_entity_link_type_glossary(conn, "sub-type") is not None


def test_migrate_keeps_an_existing_empty_glossary_empty():
    conn = store.connect(":memory:")
    store.migrate(conn)
    conn.execute("DELETE FROM statement_kind_glossary")

    store.migrate(conn)

    assert store.list_statement_kind_glossary(conn) == []
    assert store.get_statement_link_type_glossary(conn, "contains") is not None
    assert store.get_entity_link_type_glossary(conn, "sub-type") is not None


def test_re_running_is_a_no_op():
    """Migrations are idempotent: applying twice doesn't break anything."""
    conn = store.connect(":memory:")
    store.migrate(conn)
    before = _user_version(conn)
    store.migrate(conn)
    assert _user_version(conn) == before


def test_backup_schema_version_matches_runner():
    """The backup format's SCHEMA_VERSION must track the migration
    runner's CURRENT_VERSION — they describe the same notion."""
    from mycelium import backup

    assert backup.SCHEMA_VERSION == migrations.CURRENT_VERSION


@pytest.mark.parametrize(
    "command",
    [
        ["serve"],
        ["export", "archive.tar.gz"],
        ["snapshot-indexes", "indexes"],
        ["docs-site", "--profile", "kb-authoring", "--out", "site"],
        ["users", "list"],
    ],
    ids=lambda command: command[0],
)
def test_every_command_on_an_instance_below_the_floor_prints_the_refusal(
    tmp_path, monkeypatch, capsys, command
):
    from mycelium import __main__, tracing

    # `serve` would otherwise reconfigure logging for the whole test process.
    monkeypatch.setattr(tracing, "configure_logging", lambda: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with closing(store.connect(data_dir / "mycelium.db")) as conn:
        store.migrate(conn)
        conn.execute(f"PRAGMA user_version = {migrations.FLOOR_VERSION - 1}")
    (data_dir / "mycelium-auth.db").touch()
    before = {path.name: path.read_bytes() for path in data_dir.glob("*.db")}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["mycelium", "--data-dir", str(data_dir), *command])

    with pytest.raises(SystemExit) as stopped:
        __main__.main()

    assert stopped.value.code == 1
    assert f"Start the instance once on {migrations.FLOOR_RELEASE}" in (
        capsys.readouterr().err
    )
    assert {path.name: path.read_bytes() for path in data_dir.glob("*.db")} == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["data"]


def test_layout_admits_the_database_it_reads_not_its_neighbour(tmp_path):
    from mycelium import entity_layout

    for name, version in (
        ("mycelium.db", migrations.CURRENT_VERSION),
        ("renamed.db", migrations.FLOOR_VERSION - 1),
    ):
        with closing(store.connect(tmp_path / name)) as conn:
            store.migrate(conn)
            conn.execute(f"PRAGMA user_version = {version}")

    with pytest.raises(migrations.BelowUpgradeFloor):
        entity_layout.main(["--db", str(tmp_path / "renamed.db")])

    assert not (tmp_path / "entity-positions.json").exists()
