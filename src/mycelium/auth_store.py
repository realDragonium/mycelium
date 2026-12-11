"""Auth database — separate SQLite file from the substrate.

Identity (users, tokens, invites, OAuth clients/codes) lives here so
the substrate file can be swapped, restored from backup, or wiped
without affecting who can log in or what tokens are valid.

The file lives at `<data_dir>/mycelium-auth.db` alongside `mycelium.db`
and `mycelium-history.db`. Foreign keys inside this file are honored (PRAGMA
foreign_keys=ON); there are no FKs *across* files because SQLite
doesn't support cross-database FKs anyway, which is exactly the
property we want — the substrate has zero schema dependencies on
identity.

The schema is one CREATE-IF-NOT-EXISTS script.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import request_timing
from .connections import ConnectionProvider

AUTH_SCHEMA = """
-- Identities. Humans authenticate via OIDC (oidc_issuer + oidc_subject
-- populated); service accounts represent third-party agents and have
-- NULL oidc fields, only tokens. `role` gates write/admin actions;
-- per-token scope can only narrow it, never widen.
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    type          TEXT NOT NULL CHECK (type IN ('human', 'service')),
    email         TEXT,
    name          TEXT NOT NULL,
    role          TEXT NOT NULL,  -- free-form; valid roles live in code (auth.Role), not the DB
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    oidc_issuer   TEXT,
    oidc_subject  TEXT,
    created_at    TEXT NOT NULL,
    created_by    TEXT,
    last_login_at TEXT,
    UNIQUE (oidc_issuer, oidc_subject),
    UNIQUE (email)
);

-- Registered OAuth clients (typically Claude Desktop / Claude Code,
-- one row per install). Created via /register (RFC 7591 Dynamic Client
-- Registration). No client_secret column on purpose — we only accept
-- public clients with PKCE, matching the MCP spec's posture for native
-- / desktop clients.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id     TEXT PRIMARY KEY,
    client_name   TEXT,
    redirect_uris TEXT NOT NULL,   -- JSON array of allowed redirect URIs
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);

-- Opaque bearer tokens. The raw secret is shown once at creation;
-- only the sha256 hash is persisted. `prefix` is the visible-in-UI
-- identifier (myc_<prefix>_<secret>) so a user can recognize a token
-- in a list without ever seeing the secret again.
--
-- OAuth-issued tokens record which registered client minted them and
-- when they expire. Manually-minted tokens leave both NULL — they're
-- long-lived and tied only to the user.
--
-- `prev_hash` holds the secret the last refresh replaced, valid until
-- `prev_expires_at` — the expiry it already carried. A client keeps several
-- connections open on one grant (an SSE stream next to its POSTs); without
-- the overlap, the first connection to refresh unauthenticated all the
-- others mid-call.
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    prefix          TEXT NOT NULL UNIQUE,
    hash            TEXT NOT NULL,
    scope           TEXT NOT NULL,  -- free-form; narrowed against the owner's role in code
    created_at      TEXT NOT NULL,
    last_used_at    TEXT,
    revoked_at      TEXT,
    client_id       TEXT REFERENCES oauth_clients(client_id) ON DELETE SET NULL,
    expires_at      TEXT,
    prev_hash       TEXT,
    prev_expires_at TEXT
);
CREATE INDEX IF NOT EXISTS mcp_tokens_user   ON mcp_tokens (user_id);
CREATE INDEX IF NOT EXISTS mcp_tokens_hash   ON mcp_tokens (hash);
CREATE INDEX IF NOT EXISTS mcp_tokens_client ON mcp_tokens (client_id);
CREATE INDEX IF NOT EXISTS mcp_tokens_prev_hash ON mcp_tokens (prev_hash);

-- Refresh tokens of OAuth grants. A grant is one `mcp_tokens` row whose
-- secret is replaced on each refresh. A refresh token is spent on use
-- (used_at) and replaced; presenting a spent one again rotates the grant
-- once more inside `REFRESH_REUSE_GRACE` (the client retrying a refresh
-- whose response it never saw) and revokes it after.
-- Only the sha256 hash is stored, as for access tokens.
CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
    hash       TEXT PRIMARY KEY,
    token_id   TEXT NOT NULL REFERENCES mcp_tokens(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT
);
CREATE INDEX IF NOT EXISTS oauth_refresh_tokens_token ON oauth_refresh_tokens (token_id);

-- Admin-generated invites that bind an email to a role. First OIDC
-- login from the bound email consumes the invite (accepted_at
-- populated).
CREATE TABLE IF NOT EXISTS invites (
    id          TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    role        TEXT NOT NULL,  -- free-form; see auth.Role
    token       TEXT NOT NULL UNIQUE,
    invited_by  TEXT REFERENCES users(id),
    created_at  TEXT NOT NULL,
    expires_at  TEXT,
    accepted_at TEXT,
    accepted_by TEXT REFERENCES users(id)
);

-- Short-lived authorization codes for the OAuth Authorization Code
-- + PKCE flow. `code_challenge` is verified against the verifier on
-- exchange at /token. Used rows are kept (used_at populated) so
-- replay attempts produce an explicit 'already used' error; pruning
-- is left to a periodic cleanup.
CREATE TABLE IF NOT EXISTS oauth_codes (
    code                  TEXT PRIMARY KEY,
    client_id             TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    user_id               TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    redirect_uri          TEXT NOT NULL,
    code_challenge        TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL CHECK (code_challenge_method IN ('S256', 'plain')),
    scope                 TEXT,
    resource              TEXT,
    created_at            TEXT NOT NULL,
    expires_at            TEXT NOT NULL,
    used_at               TEXT
);
CREATE INDEX IF NOT EXISTS oauth_codes_expiry ON oauth_codes (expires_at);

-- One pending consent decision. The consent form posts only this id and the
-- user's answer, so the OAuth parameters cannot be chosen by whoever submits
-- the form: they are fixed when the page is rendered and read back from here.
-- `client_id` deliberately carries no foreign key — a metadata-document client
-- has no `oauth_clients` row until it is granted one.
CREATE TABLE IF NOT EXISTS oauth_consents (
    id                    TEXT PRIMARY KEY,
    user_id               TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    client_id             TEXT NOT NULL,
    redirect_uri          TEXT NOT NULL,
    code_challenge        TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL,
    scope                 TEXT,
    resource              TEXT,
    state                 TEXT,
    created_at            TEXT NOT NULL,
    expires_at            TEXT NOT NULL,
    used_at               TEXT
);
CREATE INDEX IF NOT EXISTS oauth_consents_expiry ON oauth_consents (expires_at);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open the auth DB. Same convention as `store.connect`:
    `check_same_thread=False` because uvicorn workers reuse the
    connection across requests, and `row_factory=Row` for dict-style
    access. FKs are enforced so cascade-on-user-delete works."""
    conn = sqlite3.connect(
        str(db_path), check_same_thread=False, factory=request_timing.TimedConnection
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL + a busy timeout so each request thread can hold its OWN connection:
    # a token/user write committed on one thread is visible to a read on
    # another (WAL readers see the last committed snapshot), and a concurrent
    # writer waits rather than erroring with SQLITE_BUSY. Mirrors store.connect
    # and drafts_store.connect. No-op on :memory: (unit tests pin one conn).
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


# --- per-thread connection provider -----------------------------------------
#
# Each request thread holds its OWN auth connection, opened lazily against the
# configured path and reused for the thread's life (see `ConnectionProvider`).
# `server.init()` calls `configure()` once; unit tests pin a single :memory:
# connection with `use_connection()`.

_provider: ConnectionProvider[str] = ConnectionProvider("auth", connect)


def configure(db_path: Path | str) -> None:
    """Point the provider at the auth DB file. Threads (re)open lazily."""
    _provider.configure(str(db_path))


def connection() -> sqlite3.Connection:
    """The calling thread's auth connection."""
    return _provider.connection()


def use_connection(conn: sqlite3.Connection) -> None:
    """Pin `conn` as this thread's auth connection (for :memory: / unit tests)."""
    _provider.use(conn)


def reset() -> None:
    """Forget the configured path and this thread's connection (test isolation)."""
    _provider.reset()


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(AUTH_SCHEMA)
    _expire_legacy_oauth_tokens(conn)
    conn.commit()


# Long enough that a client in daily use is not cut off by the upgrade itself.
LEGACY_OAUTH_TOKEN_GRACE = timedelta(days=30)


def _expire_legacy_oauth_tokens(conn: sqlite3.Connection) -> None:
    """Give OAuth tokens issued before access tokens expired a deadline.

    They never expired and carry no refresh token. Measured from the
    upgrade, the deadline keeps their clients working for a while; then the
    client authorizes again and gets a refresh token. Every OAuth token
    issued since has an expiry, so this touches each legacy row once."""
    conn.execute(
        "UPDATE mcp_tokens SET expires_at = ? "
        "WHERE client_id IS NOT NULL AND expires_at IS NULL",
        ((datetime.now(UTC) + LEGACY_OAUTH_TOKEN_GRACE).isoformat(),),
    )
