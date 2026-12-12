"""Auth-store migration tests.

Roles are free-form TEXT — the valid set lives in code (auth.Role), not the DB.
Older DBs carried a CHECK constraint on users.role, mcp_tokens.scope, and
invites.role; SQLite can't ALTER a CHECK in place, so `auth_store.migrate`
rebuilds the three tables (dropping the CHECK) preserving rows + FKs.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mycelium import auth_store

# Today's tables with the role CHECKs an instance may still carry when the
# floor release's start stopped before its rebuild.
_CHECKED = ("reader", "writer", "admin")
_OLD_SCHEMA = (
    auth_store.AUTH_SCHEMA.replace(
        "role          TEXT NOT NULL,",
        f"role          TEXT NOT NULL CHECK (role IN {_CHECKED}),",
    )
    .replace(
        "scope           TEXT NOT NULL,",
        f"scope           TEXT NOT NULL CHECK (scope IN {_CHECKED}),",
    )
    .replace(
        "role        TEXT NOT NULL,",
        f"role        TEXT NOT NULL CHECK (role IN {_CHECKED}),",
    )
)


def _seed_old_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_OLD_SCHEMA)
    # Seed representative rows so we can confirm migrate preserves data
    # and FK references survive the rebuild.
    conn.execute(
        "INSERT INTO users (id, type, name, role, status, created_at) "
        "VALUES ('u1', 'human', 'Alice', 'admin', 'active', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO users (id, type, name, role, status, created_at) "
        "VALUES ('u2', 'service', 'Bot', 'writer', 'active', '2026-01-02')"
    )
    conn.execute(
        "INSERT INTO oauth_clients (client_id, redirect_uris, created_at) "
        "VALUES ('c1', '[]', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO mcp_tokens (id, user_id, name, prefix, hash, scope, created_at) "
        "VALUES ('t1', 'u1', 'tok', 'abc123', 'sha', 'admin', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO invites (id, email, role, token, invited_by, created_at) "
        "VALUES ('i1', 'b@x.test', 'writer', 'invtok', 'u1', '2026-01-01')"
    )
    conn.commit()
    return conn


def test_migrate_drops_role_check_and_preserves_rows(tmp_path):
    """Seed an old-schema (CHECK-constrained) DB, run migrate, confirm the
    CHECK is gone — an arbitrary new role inserts — and original rows survive."""
    db_path = tmp_path / "auth.db"
    seed = _seed_old_db(db_path)
    seed.close()

    conn = auth_store.connect(db_path)
    auth_store.migrate(conn)

    # A role in NO enum (not even 'drafter') now inserts — proof roles are
    # free-form and adding one never needs a DB change. The old CHECK would
    # have rejected this with IntegrityError.
    conn.execute(
        "INSERT INTO users (id, type, name, role, status, created_at) "
        "VALUES ('u3', 'service', 'Analyst', 'analyst', 'active', '2026-05-26')"
    )
    conn.execute(
        "INSERT INTO mcp_tokens (id, user_id, name, prefix, hash, scope, created_at) "
        "VALUES ('t2', 'u3', 'tok-a', 'def456', 'sha2', 'analyst', '2026-05-26')"
    )
    conn.execute(
        "INSERT INTO invites (id, email, role, token, invited_by, created_at) "
        "VALUES ('i2', 'd@x.test', 'analyst', 'invtok2', 'u1', '2026-05-26')"
    )
    conn.commit()

    # Pre-existing rows are untouched.
    rows = conn.execute("SELECT id, role FROM users ORDER BY id").fetchall()
    assert [(r["id"], r["role"]) for r in rows] == [
        ("u1", "admin"),
        ("u2", "writer"),
        ("u3", "analyst"),
    ]
    tok = conn.execute(
        "SELECT user_id, scope FROM mcp_tokens WHERE id = 't1'"
    ).fetchone()
    assert tok["user_id"] == "u1" and tok["scope"] == "admin"

    # FKs survived the rebuild — invited_by still resolves.
    inv = conn.execute(
        "SELECT i.role, u.name FROM invites i JOIN users u ON u.id = i.invited_by WHERE i.id = 'i1'"
    ).fetchone()
    assert inv["role"] == "writer" and inv["name"] == "Alice"

    # Indexes restored.
    idx = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='mcp_tokens'"
        ).fetchall()
    }
    assert "mcp_tokens_user" in idx and "mcp_tokens_hash" in idx


def test_migrate_turns_askers_into_readers_and_logs_the_count(caplog):
    conn = _seed_old_db(Path(":memory:"))
    auth_store.migrate(conn)
    conn.execute("UPDATE users SET role = 'asker' WHERE id = 'u2'")
    conn.execute(
        "INSERT INTO mcp_tokens (id, user_id, name, prefix, hash, scope, created_at, "
        "client_id) VALUES ('t2', 'u2', 'oauth', 'def456', 'sha2', 'asker', "
        "'2026-01-02', 'c1')"
    )
    conn.execute("UPDATE invites SET role = 'asker'")

    with caplog.at_level("WARNING", logger="mycelium.auth"):
        auth_store.migrate(conn)

    assert conn.execute("SELECT role FROM users WHERE id = 'u2'").fetchone()[0] == (
        "reader"
    )
    assert conn.execute("SELECT scope FROM mcp_tokens WHERE id = 't2'").fetchone()[
        0
    ] == ("reader")
    assert conn.execute("SELECT role FROM invites").fetchone()[0] == "reader"
    assert [r.getMessage() for r in caplog.records] == [
        "1 users with the retired asker role now have reader",
        "1 mcp_tokens with the retired asker role now have reader",
        "1 invites with the retired asker role now have reader",
    ]


@pytest.mark.parametrize("table", ["users", "mcp_tokens", "invites"])
def test_failed_copy_rolls_back_rebuild_and_can_be_retried(table):
    conn = _seed_old_db(Path(":memory:"))
    conn.execute("PRAGMA foreign_keys = ON")
    before_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
    ).fetchone()["sql"]
    # Named columns, not SELECT *: a completed migrate may add columns, and
    # what this test is about is that no row is lost or rewritten.
    kept = ", ".join(c["name"] for c in conn.execute(f"PRAGMA table_info({table})"))
    before_rows = [tuple(row) for row in conn.execute(f"SELECT {kept} FROM {table}")]

    def deny_copy(action, name, _column, _database, _trigger):
        if action == sqlite3.SQLITE_INSERT and name == f"{table}_new":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        conn.set_authorizer(deny_copy)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            auth_store._drop_role_check(conn)
        conn.set_authorizer(None)
        assert not conn.in_transaction
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB '*_new'"
            ).fetchall()
            == []
        )
        assert (
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
            ).fetchone()["sql"]
            == before_sql
        )
        assert [
            tuple(row) for row in conn.execute(f"SELECT {kept} FROM {table}")
        ] == before_rows

        auth_store.migrate(conn)
        assert [
            tuple(row) for row in conn.execute(f"SELECT {kept} FROM {table}")
        ] == before_rows
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert auth_store._drop_role_check(conn) is False
    finally:
        conn.close()


def test_migrate_adds_the_previous_expiry_a_stopped_start_left_out():
    conn = auth_store.connect(":memory:")
    auth_store.migrate(conn)
    conn.execute("ALTER TABLE mcp_tokens DROP COLUMN prev_expires_at")

    auth_store.migrate(conn)

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(mcp_tokens)")}
    assert {"prev_hash", "prev_expires_at"} <= columns
