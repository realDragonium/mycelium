"""Versioned schema migrations for the substrate.

SQLite's `user_version` PRAGMA records the substrate's schema version.
`store.migrate` calls `admit` before it changes anything, then creates what
`SCHEMA` in store/kernel.py declares, then calls `apply_migrations`, which
runs every pending function in `MIGRATIONS` in order. Each migration commits
independently, so a failure halts the chain at the last successful version
rather than leaving the database torn.

`FLOOR_VERSION` is the oldest schema this build upgrades, the one
`FLOOR_RELEASE` leaves behind. An older database is refused untouched; its
migrations ship with that release, not this one. A new database is empty when
`admit` sees it and is stamped current, since `SCHEMA` creates it complete.

A future schema change adds:
1. A new migration function below.
2. A new tuple in `MIGRATIONS`.
3. Updates to `SCHEMA` in store/kernel.py so new databases pick it up directly.
4. A fixture of the new shape, captured once the tests pass:
   `uv run python scripts/capture_migration_fixture.py`.

`tests/test_migration_fixtures.py` starts the build on a populated instance
of every schema version since the floor and fails if the upgrade loses a row
or ends in a schema a new database would not have. A migration that drops or
rewrites rows on purpose declares it in that test's `REWRITES`. The same
test covers the auxiliary databases (auth, drafts, prompts), whose stores
upgrade themselves without a version number, so step 4 applies to them too.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

FLOOR_VERSION = 32
FLOOR_RELEASE = "v0.8.4"


class BelowUpgradeFloor(RuntimeError):
    """A substrate or an archive is older than this build upgrades."""


def _gap_reasons(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE knowledge_gaps ADD COLUMN closing_reason TEXT")
    conn.execute(
        "UPDATE knowledge_gaps SET closing_reason = ("
        "SELECT c.reason FROM curation_attempts c WHERE c.item_id = knowledge_gaps.id "
        "AND c.outcome IN ('resolved', 'not_applicable') "
        "AND c.attempted_by = COALESCE(knowledge_gaps.resolved_by, knowledge_gaps.dismissed_by)) "
        "WHERE resolved_at IS NOT NULL OR dismissed_at IS NOT NULL"
    )


# Ordered registry. Tuple format: (target_version, migration_fn), with every
# target above `FLOOR_VERSION`. The runner bumps `user_version` to the target
# after each one commits.
MIGRATIONS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [
    (33, _gap_reasons)
]

CURRENT_VERSION: int = MIGRATIONS[-1][0] if MIGRATIONS else FLOOR_VERSION


def require_supported(conn: sqlite3.Connection) -> bool:
    """Refuse a substrate older than the upgrade floor or newer than this
    build, without changing it. An empty unversioned database passes, since
    it is a new one; the result says whether the substrate has been created.
    A new one gets its first tables and its version together, so a version without
    tables is damage and never counts as created."""
    version, empty = _version_and_emptiness(conn)
    if version > CURRENT_VERSION:
        raise RuntimeError(
            f"database schema version {version} is newer than this build's "
            f"latest known version {CURRENT_VERSION}; aborting to avoid running "
            "against an unknown-future schema (downgrade or upgrade the build)"
        )
    if version >= FLOOR_VERSION:
        return not empty
    if version == 0 and empty:
        return False
    found = (
        f"is at schema version {version}"
        if version
        else "is from before schema versions were recorded"
    )
    raise BelowUpgradeFloor(
        f"This Mycelium database {found}; this build upgrades one from "
        f"{FLOOR_RELEASE} (schema version {FLOOR_VERSION}) or newer. Nothing "
        f"was changed. Start the instance once on {FLOOR_RELEASE}, which "
        "brings the database up to date, then upgrade to this build."
    )


def stamp_new(conn: sqlite3.Connection) -> None:
    """Give a new substrate the current version, inside the transaction that
    creates its first tables: an interrupted first start then leaves either
    nothing or a substrate a retry admits."""
    _set_user_version(conn, CURRENT_VERSION)


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Run every migration above the version of an admitted substrate."""
    current = _get_user_version(conn)
    for target, fn in MIGRATIONS:
        if target <= current:
            continue
        name = _migration_name(fn)
        logger.info("substrate migration v%d (%s): starting", target, name)
        started = time.monotonic()
        fn(conn)
        _set_user_version(conn, target)
        conn.commit()
        logger.info(
            "substrate migration v%d (%s): done in %.1fs",
            target,
            name,
            time.monotonic() - started,
        )


def _migration_name(fn: Callable[[sqlite3.Connection], None]) -> str:
    """`_migration_v21_audience_labels` → `audience labels`."""
    return fn.__name__.removeprefix("_migration_").partition("_")[2].replace("_", " ")


def _version_and_emptiness(conn: sqlite3.Connection) -> tuple[int, bool]:
    """Read in one statement, so a database another process is creating is
    never seen with its tables but without its version."""
    version, objects = conn.execute(
        "SELECT (SELECT user_version FROM pragma_user_version), "
        "(SELECT COUNT(*) FROM main.sqlite_master)"
    ).fetchone()
    return int(version), objects == 0


def _get_user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _set_user_version(conn: sqlite3.Connection, version: int) -> None:
    # PRAGMA writes can't be parameterized; the int is sourced from
    # MIGRATIONS so there's no injection surface.
    conn.execute(f"PRAGMA user_version = {int(version)}")
