"""The SQLite databases the engine keeps in its data directory.

`FILES` is the list a deployment must replicate and restore; read it with
`mycelium databases` rather than copying it. A restore that misses a file is
silent on its own: the engine recreates that database empty and serves on, so
`check_restore` looks for the one shape a fresh install never has — a
substrate holding knowledge beside a missing peer.

`require_openable` is the admission every entry that opens an instance passes
first. It only reads, so a refused data directory is left as it was found.
The substrate's version is the upgrade floor, but each database commits its
own upgrade, so the auth and drafts databases are held to the floor by their
tables.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from . import migrations

logger = logging.getLogger(__name__)

SUBSTRATE = "mycelium.db"

# Each database, with the earliest substrate schema version (`user_version`)
# whose engine created it on every start. A populated substrate at or past
# that version can only lack the file through a partial restore; an older one
# may predate the file and be upgrading. Migrations v1-v5 shipped with the
# first commit, which already created history, auth and drafts; prompts
# arrived before v7. A new database gets `migrations.CURRENT_VERSION + 1`, so
# it is checked once a later migration proves the substrate has run its code.
FILES: dict[str, int] = {
    SUBSTRATE: 0,
    "mycelium-history.db": 5,
    "mycelium-auth.db": 5,
    "mycelium-drafts.db": 5,
    "mycelium-prompts.db": 7,
    "mycelium-media.db": 25,
}


class SubstrateMissing(RuntimeError):
    """Other databases of an instance are present without its substrate."""


def require_openable(data_dir: Path) -> None:
    """Refuse a data directory this build must not open: a substrate below
    the upgrade floor or from a newer build, or other databases left without
    their substrate, which is a partial restore and not a new instance."""
    substrate = data_dir / SUBSTRATE
    if substrate.exists():
        with closing(read_only(substrate)) as conn:
            created = migrations.require_supported(conn)
        if created:
            _require_upgraded_tables(data_dir)
            return
    orphans = [
        name for name in FILES if name != SUBSTRATE and _present(data_dir / name)
    ]
    if orphans:
        raise SubstrateMissing(
            f"{data_dir} holds {', '.join(orphans)} but no {SUBSTRATE} with "
            "content. That is a data directory restored without its substrate, "
            "not a new instance, and starting on it would create an empty "
            f"knowledge base beside the old data. Restore {SUBSTRATE} with the "
            "files `mycelium databases` lists, or move these files away to "
            "start a new instance. Nothing was changed."
        )


def _require_upgraded_tables(data_dir: Path) -> None:
    """Refuse an auth or drafts database whose tables this build's start
    would not bring to its own: the release at the upgrade floor never
    finished upgrading it, or the file is older than the substrate beside it."""
    from . import (  # local import: these reach modules that import this one
        auth_store,
        docs_store,
        drafts_store,
    )

    def migrate_drafts(conn: sqlite3.Connection) -> None:
        drafts_store.migrate(conn)
        docs_store.migrate(conn)

    upgrades: dict[str, Callable[[sqlite3.Connection], None]] = {
        "mycelium-auth.db": auth_store.migrate,
        "mycelium-drafts.db": migrate_drafts,
    }
    for name, migrate in upgrades.items():
        if not _present(data_dir / name):
            continue
        with closing(read_only(data_dir / name)) as conn:
            found = [
                sql
                for (sql,) in conn.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
                )
            ]
        expected = _columns_after(migrate, [])
        assert expected is not None
        upgraded = _columns_after(migrate, found)
        if upgraded is None or any(
            upgraded[table] != columns for table, columns in expected.items()
        ):
            raise migrations.BelowUpgradeFloor(
                f"{name} in {data_dir} does not have the tables "
                f"{migrations.FLOOR_RELEASE} leaves, so its upgrade there did "
                "not finish or the file comes from an older backup. Nothing "
                f"was changed. Start the instance once on "
                f"{migrations.FLOOR_RELEASE} until it is ready, then upgrade "
                "to this build."
            )


def _columns_after(
    migrate: Callable[[sqlite3.Connection], None], schema: list[str]
) -> dict[str, set[str]] | None:
    """Each table's columns once `migrate` has run on an empty database with
    `schema`; None when it cannot run there."""
    from . import drafts_store  # local import: see _require_upgraded_tables

    with closing(drafts_store.connect(":memory:")) as conn:
        try:
            for statement in schema:
                conn.execute(statement)
            migrate(conn)
        except sqlite3.Error:
            return None
        tables = [
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        ]
        return {
            table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for table in tables
        }


def read_only(path: Path) -> sqlite3.Connection:
    """A connection that cannot change the database, not even its journal
    mode, for checks that must leave a refused instance as it was found."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def partial_restore(data_dir: Path) -> tuple[str, ...]:
    """Databases missing beside a populated substrate that has run code
    creating them.

    Only meaningful before startup opens the data directory: the engine then
    creates every missing database empty and the evidence is gone."""
    substrate = data_dir / SUBSTRATE
    if not _present(substrate):
        return ()
    with closing(sqlite3.connect(substrate)) as conn:
        if not _holds_knowledge(conn):
            return ()
        (version,) = conn.execute("PRAGMA user_version").fetchone()
    return tuple(
        name
        for name, since in FILES.items()
        if name != SUBSTRATE and version >= since and not _present(data_dir / name)
    )


def check_restore(data_dir: Path) -> tuple[str, ...]:
    """Log a partial restore at error level and return the missing databases."""
    missing = partial_restore(data_dir)
    if missing:
        names = ", ".join(missing)
        logger.error(
            "PARTIAL RESTORE: %s holds knowledge but %s %s missing from %s at "
            "startup. This is not a fresh instance: the data directory was "
            "restored without every database, and the engine is now recreating "
            "%s empty. Whatever was kept there (users and tokens, drafts, "
            "prompt texts and settings, audit history) is absent from this "
            "instance, and settings may have been re-imported from the "
            "environment. Restore every file `mycelium databases` lists and "
            "restart. (Expected once after `mycelium import` of an archive "
            "that omitted this data.)",
            SUBSTRATE,
            names,
            "was" if len(missing) == 1 else "were",
            data_dir,
            names,
        )
    return missing


def _present(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _holds_knowledge(conn: sqlite3.Connection) -> bool:
    tables = {
        name
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('statements', 'entities')"
        )
    }
    return any(
        conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]
        for table in tables
    )
