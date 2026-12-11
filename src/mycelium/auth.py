"""Authentication & authorization for the HTTP / MCP surface.

Three concepts:

- **Toggle.** `MYCELIUM_AUTH` env var. Default `off` so local single-user
  setups keep working unchanged. When off, every request runs as a
  synthetic `local-admin` principal — no login, no token required, all
  permissions granted. When `on`, every request must carry a resolvable
  session cookie or bearer token, or it's rejected by `require_auth`.

- **Principal.** The acting identity for a request. May be a stored
  `users` row (resolved from a session or token) or the synthetic
  local-admin when the toggle is off. Always present on
  `request.state.principal` after the middleware runs — handlers never
  have to None-check it.

- **MCP tokens.** Opaque, format `myc_<prefix>_<secret>`. The prefix is
  stored in plaintext for UI display; the secret part is sha256-hashed
  and never stored raw. The full token is returned to the user exactly
  once at creation. Scopes (`reader` / `writer` / `admin`) are capped at
  the owner's role at issuance time and re-clamped against the live
  user role on every request (so demoting a user immediately narrows
  every token they hold).

The synthetic local-admin has id `local-admin`, role `admin`, and never
appears in the `users` table — it's purely an in-memory placeholder so
the rest of the codebase can treat the principal uniformly regardless
of toggle state.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import logging
import os
import secrets
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from .require import require

Role = Literal["reader", "drafter", "writer", "admin"]
UserType = Literal["human", "service"]
Scope = Literal["reader", "drafter", "writer", "admin"]

# Ordering used both to clamp a token's scope against its owner's role
# and to compare a principal's role against a tool's required role.
# Lower-privilege scopes are always allowed; never widen. Drafter sits
# between reader and writer: a drafter can call every write/delete/merge
# tool, but the call body redirects to a draft instead of mutating the
# substrate (see `server.tool` wrapper). Reader is the minimum: every
# account reads every statement.
_ROLE_RANK: dict[str, int] = {
    "reader": 0,
    "drafter": 1,
    "writer": 2,
    "admin": 3,
}

#: The role below reader that could only call `ask`. Older backups and
#: settings may still name it; it reads as reader.
RETIRED_ASKER = "asker"

LOCAL_ADMIN_ID = "local-admin"
TOKEN_PREFIX = "myc"


# --- principal -------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """The acting identity for a request.

    `synthetic=True` flags the local-admin placeholder used when auth
    is disabled. Handlers that record attribution should still write
    `id` to `created_by` — having `local-admin` show up in audit fields
    is the honest answer when no real user is signed in.
    """

    id: str
    name: str
    role: Role
    type: UserType
    synthetic: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def can_write(self) -> bool:
        return self.role in ("writer", "admin")


LOCAL_ADMIN = Principal(
    id=LOCAL_ADMIN_ID,
    name="Local admin",
    role="admin",
    type="human",
    synthetic=True,
)


# Active principal for the current request / task. Set by `AuthMiddleware`
# right after resolving credentials; read by the MCP `@tool` wrapper to
# gate writes (the FastAPI handlers gate via `_enforce_role` directly on
# the request, but MCP tools live inside a Starlette sub-app and don't
# have the parent request object in scope).
#
# ContextVar (not threadlocal) so async tasks under the same request
# inherit the value automatically without manual plumbing.
current_principal: contextvars.ContextVar[Principal | None] = contextvars.ContextVar(
    "mycelium_current_principal",
    default=None,
)


# MCP session id for the current request. Populated by `AuthMiddleware`
# from the `mcp-session-id` header that the streamable-HTTP transport
# sets after `initialize`. Read by the drafter-redirect path in
# `server.tool` to find/create a per-session auto-draft. None for
# non-MCP requests (e.g. /api/* calls from the UI) — those never need
# session-scoped drafts.
current_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mycelium_current_session_id",
    default=None,
)


# --- role classification --------------------------------------------------
# Tool function names in `mycelium.server` are the source of truth for what a
# tool does. Read tools start with one of `_READ_PREFIXES`; destructive
# operations start with `_ADMIN_PREFIXES`; everything else is a write.
# Used by both the REST mirror (http/tool_routes.py) and the MCP @tool wrapper
# (server/registry.py) so the two surfaces enforce the same policy.

_READ_PREFIXES = ("list_", "get_", "search_", "grep_", "discover_", "find_")
_ADMIN_PREFIXES = ("delete_", "merge_")


def required_role_for(func_name: str) -> Role:
    if func_name.startswith(_ADMIN_PREFIXES):
        return "admin"
    if func_name.startswith(_READ_PREFIXES):
        return "reader"
    return "writer"


def principal_satisfies(principal: Principal, required: str) -> bool:
    # Drafters can invoke every write/delete/merge tool: the @tool wrapper
    # intercepts and redirects their calls to a draft instead of touching
    # the substrate. So for gate purposes a drafter satisfies writer AND
    # admin requirements. Reads still gate normally (drafter > reader).
    if principal.role == "drafter" and required in ("writer", "admin"):
        return True
    return _ROLE_RANK[principal.role] >= _ROLE_RANK[required]


def is_valid_role(role: str) -> bool:
    """True when `role` is one of the recognized roles. Used to validate
    externally-supplied role names (e.g. the JIT default role from an env
    var) before trusting them to grant a privilege level."""
    return role in _ROLE_RANK


def principal_has_real_role(principal: Principal, required: str) -> bool:
    """Strict role check that *ignores* the drafter-equivalence shortcut.

    Used by curator-only operations (approve/reject a draft) where the
    redirect-friendly behaviour of `principal_satisfies` would let a
    drafter through and break the replay path. Pure rank comparison —
    a drafter does not pass `required='writer'` here.
    """
    return _ROLE_RANK[principal.role] >= _ROLE_RANK[required]


#: The web app's "Propose as draft" marker. A real writer or admin sending it
#: acts as a drafter for that request, exactly as a drafter-scoped token does,
#: so their substrate writes take the drafter redirect onto their own draft.
PROPOSE_HEADER = "x-mycelium-propose"


def proposing(principal: Principal, marker: str | None) -> Principal:
    """`principal` narrowed to a drafter when the request carries the marker.

    Only narrows: a reader stays a reader and a drafter is one already, so the
    marker grants nothing to a caller who could not write live."""
    if marker != "draft" or not principal_has_real_role(principal, "writer"):
        return principal
    return replace(principal, role="drafter")


class RoleRequired(PermissionError):
    """The caller's role doesn't clear a check made inside a tool body.

    A `PermissionError`, but its own type so the HTTP layer can answer 403
    for it without also swallowing a filesystem PermissionError."""


# --- toggle ---------------------------------------------------------------


def is_enabled() -> bool:
    """Read the toggle. Defaults to off — a fresh checkout running
    `mycelium serve` works with no env vars and no Auth0 config."""
    return (os.environ.get("MYCELIUM_AUTH") or "off").lower() == "on"


# --- email-domain policy ----------------------------------------------------


def _domain_list(var: str) -> frozenset[str]:
    """A comma-separated domain list from env var `var`, lowercased, with a
    leading `@` tolerated so both `example.com` and `@example.com` work."""
    raw = os.environ.get(var) or ""
    return frozenset(d.strip().lstrip("@").lower() for d in raw.split(",") if d.strip())


def _email_domain(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.strip().rpartition("@")[2].lower() or None


def allowed_email_domains() -> frozenset[str] | None:
    """`MYCELIUM_ALLOWED_EMAIL_DOMAINS`, or None when no domain policy applies
    (unset, or auth off). A domain matches exactly: subdomains are not
    included, so `example.com` admits neither `sub.example.com` nor
    `evil-example.com`."""
    if not is_enabled():
        return None
    return _domain_list("MYCELIUM_ALLOWED_EMAIL_DOMAINS") or None


def email_domain_allowed(email: str | None) -> bool:
    allowed = allowed_email_domains()
    return allowed is None or _email_domain(email) in allowed


def blocked_by_domain_policy(user_type: str, email: str | None) -> bool:
    """Whether the domain policy shuts this user out. Service accounts are
    token-only identities an admin creates, with no email to judge, so the
    policy leaves them alone; a human without a stored email is blocked."""
    return user_type == "human" and not email_domain_allowed(email)


def _log_domain_refusal(where: str, email: str | None, reason: str) -> None:
    logging.getLogger("mycelium.auth").info(
        "domain policy refused %s: %s (domain=%s)",
        where,
        reason,
        _email_domain(email) or "-",
    )


def check_domain_policy() -> None:
    """Refuse to start when a JIT domain lies outside the allowed domains: the
    operator asked to auto-provision people the policy would then shut out."""
    allowed = allowed_email_domains()
    if allowed is None:
        return
    stray = _domain_list("MYCELIUM_JIT_DOMAINS") - allowed
    if stray:
        raise RuntimeError(
            "MYCELIUM_JIT_DOMAINS lists domains missing from "
            f"MYCELIUM_ALLOWED_EMAIL_DOMAINS: {', '.join(sorted(stray))}"
        )


class EmailDomainNotAllowed(PermissionError):
    """An OIDC login whose verified email is outside the allowed domains."""


# --- token helpers --------------------------------------------------------


def generate_token(prefix: str | None = None) -> tuple[str, str, str]:
    """Mint a new MCP token. Returns `(raw_token, prefix, hash)`.

    Format: `myc_<6char-prefix>_<43char-secret>` (≈256 bits of entropy
    in the secret). The prefix is also random so users can recognize
    one token among many in the UI without ever re-seeing the secret.
    Only `prefix` and `hash` are persisted; `raw_token` is returned to
    the caller once and never reconstructable afterward. A refreshed OAuth
    grant passes its existing prefix so the user still recognizes it.
    """
    prefix = prefix or secrets.token_hex(3)  # 6 hex chars
    secret = secrets.token_urlsafe(32)
    raw = f"{TOKEN_PREFIX}_{prefix}_{secret}"
    return raw, prefix, hash_token(raw)


def hash_token(raw: str) -> str:
    """sha256 of the full token string, lowercase hex. Used at both
    issuance (to store) and verification (to look up)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_bearer(header_value: str | None) -> str | None:
    """Extract a `myc_…` token from an `Authorization: Bearer …` header.
    Returns None when the header is missing, not a bearer, or doesn't
    carry a mycelium-formatted token. Defensive: callers can treat any
    None as 'no usable credential present.'"""
    if not header_value:
        return None
    parts = header_value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token.startswith(f"{TOKEN_PREFIX}_"):
        return None
    return token


# --- principal resolution -------------------------------------------------


def _clamp_scope(scope: str, role: str) -> Role:
    """A token's effective role is min(scope, current_user_role). Lets
    admins demote themselves at issuance time (a read-only token for a
    sandbox agent) AND lets a later user demotion narrow every existing
    token transparently."""
    if _ROLE_RANK[scope] <= _ROLE_RANK[role]:
        return scope  # type: ignore[return-value]
    return role  # type: ignore[return-value]


#: Why a presented bearer token was refused. `expired_no_refresh` singles out
#: an OAuth grant whose access token ran out and that has no refresh token
#: left to renew it — its client cannot recover on its own and the person has
#: to connect again, so it is worth telling apart from an ordinary expiry.
TokenRefusalReason = Literal[
    "unknown",
    "revoked",
    "expired",
    "expired_no_refresh",
    "user_inactive",
    "email_domain",
]


@dataclass(frozen=True, slots=True)
class TokenRefusal:
    """What a refused token was, for the log line that reports the 401.
    Carries no secret: `prefix` is the identifier already shown in the UI."""

    reason: TokenRefusalReason
    prefix: str | None = None
    client_id: str | None = None


def resolve_token(conn: sqlite3.Connection, raw_token: str) -> Principal | None:
    """Look up a bearer token and return the authenticated principal, or None
    when it is unknown, revoked, expired, or its owner is suspended/missing.
    `examine_token` reports which of those it was."""
    resolved = examine_token(conn, raw_token)
    return resolved if isinstance(resolved, Principal) else None


def examine_token(conn: sqlite3.Connection, raw_token: str) -> Principal | TokenRefusal:
    """`resolve_token` with the refusal spelled out. Reads only;
    `record_token_use` notes the use.

    A grant's previous secret stays valid until the expiry it was issued with
    (`prev_hash` / `prev_expires_at`), so a client that holds one connection
    open while another refreshes keeps working to the end of the token it
    already had.
    """
    presented = hash_token(raw_token)
    row = conn.execute(
        """
        SELECT t.id AS token_id, t.scope, t.revoked_at, t.hash, t.expires_at,
               t.prev_hash, t.prev_expires_at, t.prefix, t.client_id,
               u.id AS user_id, u.name, u.role, u.type, u.status, u.email
        FROM mcp_tokens t
        JOIN users u ON u.id = t.user_id
        WHERE t.hash = ? OR t.prev_hash = ?
        """,
        (presented, presented),
    ).fetchone()
    if row is None:
        return TokenRefusal("unknown")
    refused = functools.partial(
        TokenRefusal, prefix=row["prefix"], client_id=row["client_id"]
    )
    if row["revoked_at"] is not None:
        return refused("revoked")
    expires_at = (
        row["expires_at"] if row["hash"] == presented else row["prev_expires_at"]
    )
    now = datetime.now(UTC)
    if expires_at is not None and datetime.fromisoformat(expires_at) <= now:
        renewable = _grant_can_renew(conn, row["token_id"], now)
        return refused("expired" if renewable else "expired_no_refresh")
    if row["status"] != "active":
        return refused("user_inactive")
    if blocked_by_domain_policy(row["type"], row["email"]):
        _log_domain_refusal(
            f"token of user {row['user_id']}", row["email"], "email domain not allowed"
        )
        return refused("email_domain")
    return Principal(
        id=row["user_id"],
        name=row["name"],
        role=_clamp_scope(row["scope"], row["role"]),
        type=row["type"],
    )


def _grant_can_renew(conn: sqlite3.Connection, token_id: str, now: datetime) -> bool:
    """Whether an expired OAuth grant still has a refresh token its client can
    spend. A manually-minted token never reaches this question — it has no
    expiry."""
    row = conn.execute(
        "SELECT 1 FROM oauth_refresh_tokens "
        "WHERE token_id = ? AND used_at IS NULL AND expires_at > ? LIMIT 1",
        (token_id, now.isoformat()),
    ).fetchone()
    return row is not None


#: How far behind a token's `last_used_at` may run. It tells an admin roughly
#: when a token was last used; writing it on every request would make every
#: token-authenticated read a write that queues on the process's write lock.
TOKEN_USE_RESOLUTION = timedelta(minutes=1)


def record_token_use(conn: sqlite3.Connection, raw_token: str) -> None:
    """Bump the token's `last_used_at` once it is `TOKEN_USE_RESOLUTION` old,
    in a transaction of its own."""
    from . import store

    presented = hash_token(raw_token)
    row = conn.execute(
        "SELECT id, last_used_at FROM mcp_tokens WHERE hash = ? OR prev_hash = ?",
        (presented, presented),
    ).fetchall()
    now = datetime.now(UTC)
    if not row or (
        row[0]["last_used_at"] is not None
        and now - datetime.fromisoformat(row[0]["last_used_at"]) < TOKEN_USE_RESOLUTION
    ):
        return
    with store.transaction(conn):
        conn.execute(
            "UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?",
            (now.isoformat(), row[0]["id"]),
        )


def resolve_session_user(
    conn: sqlite3.Connection, user_id: str | None
) -> Principal | None:
    """Look up a session-cookie-derived user id. Returns None when the
    id no longer maps to an active user (account deleted or suspended
    mid-session) or whose email domain the policy no longer allows."""
    if not user_id:
        return None
    row = conn.execute(
        "SELECT id, name, role, type, status, email FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if row is None or row["status"] != "active":
        return None
    if blocked_by_domain_policy(row["type"], row["email"]):
        _log_domain_refusal(
            f"user {row['id']}", row["email"], "email domain not allowed"
        )
        return None
    return Principal(id=row["id"], name=row["name"], role=row["role"], type=row["type"])


# --- user / token writes --------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create_user(
    conn: sqlite3.Connection,
    *,
    name: str,
    role: Role,
    type: UserType,
    email: str | None = None,
    oidc_issuer: str | None = None,
    oidc_subject: str | None = None,
    created_by: str | None = None,
) -> str:
    """Insert a `users` row and return its id."""
    user_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO users
            (id, type, email, name, role, status, oidc_issuer, oidc_subject,
             created_at, created_by)
        VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
        """,
        (
            user_id,
            type,
            email,
            name,
            role,
            oidc_issuer,
            oidc_subject,
            _now(),
            created_by,
        ),
    )
    return user_id


def issue_token(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    name: str,
    scope: Scope,
) -> tuple[str, str]:
    """Mint and persist a new MCP token. Returns `(raw_token, token_id)`.
    The raw token is the one-time secret to show the user; the token_id
    is the row id for later management.

    Caller is expected to have already validated that `scope` is ≤ the
    issuing user's role — `resolve_token` re-clamps at lookup time, but
    accepting a scope > role at issuance would be a UI bug, not a
    security one (the clamp would silently demote it).
    """
    raw, prefix, h = generate_token()
    token_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO mcp_tokens
            (id, user_id, name, prefix, hash, scope, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (token_id, user_id, name, prefix, h, scope, _now()),
    )
    return raw, token_id


def revoke_token(conn: sqlite3.Connection, token_id: str) -> None:
    """Mark a token revoked. Idempotent: a second revoke is a no-op."""
    conn.execute(
        "UPDATE mcp_tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
        (_now(), token_id),
    )


# --- HTTP admin surface: user / token / invite queries --------------------
# Named helpers backing the /api/me and /api/admin endpoints. Each endpoint
# stays translation-only (parse request → call helper → serialize row);
# every query and every business rule (token ownership, the last-admin
# guard) lives here. Reads return raw `sqlite3.Row`s so the HTTP layer keeps
# its own presentation shaping. Not-found conditions raise `LookupError`
# (endpoints map that to 404); rule violations raise `ValueError` (mapped to
# 400 by the app-wide handler).


def owner_id_for(principal: Principal) -> str:
    """The `users.id` that owns a principal's personal tokens. The synthetic
    local-admin owns its tokens under `LOCAL_ADMIN_ID`, not its in-memory
    placeholder id."""
    return LOCAL_ADMIN_ID if principal.synthetic else principal.id


_TOKEN_COLUMNS = (
    "id, user_id, name, prefix, scope, created_at, last_used_at, revoked_at, client_id"
)


def list_tokens(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    """Every MCP token owned by `user_id`, newest first. Revoked tokens are
    included (the UI greys them out rather than hiding them)."""
    return conn.execute(
        f"SELECT {_TOKEN_COLUMNS} FROM mcp_tokens "
        "WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()


def get_token(conn: sqlite3.Connection, token_id: str) -> sqlite3.Row | None:
    """A single token row by id, or None. Used to read back a freshly minted
    token for serialization."""
    row: sqlite3.Row | None = conn.execute(
        f"SELECT {_TOKEN_COLUMNS} FROM mcp_tokens WHERE id = ?",
        (token_id,),
    ).fetchone()
    return row


def _ensure_local_admin_row(conn: sqlite3.Connection) -> str:
    """Lazily materialize a real `users` row for the synthetic local-admin so
    it can own tokens, and return its id (`LOCAL_ADMIN_ID`). The row stays
    invisible until auth is switched on."""
    existing = conn.execute(
        "SELECT id FROM users WHERE id = ?", (LOCAL_ADMIN_ID,)
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO users (id, type, name, role, status, created_at) "
            "VALUES (?, 'human', 'Local admin', 'admin', 'active', ?)",
            (LOCAL_ADMIN_ID, _now()),
        )
    return LOCAL_ADMIN_ID


def mint_own_token(
    conn: sqlite3.Connection,
    *,
    principal: Principal,
    name: str,
    scope: Scope,
) -> tuple[str, sqlite3.Row]:
    """Mint a token owned by the calling principal, capping `scope` at the
    principal's current role. Returns `(raw_token, token_row)` — the raw secret to show once plus the persisted row for
    serialization."""
    capped = _clamp_scope(scope, principal.role)
    owner_id = _ensure_local_admin_row(conn) if principal.synthetic else principal.id
    raw, token_id = issue_token(conn, user_id=owner_id, name=name, scope=capped)
    row = require(get_token(conn, token_id), "token just issued")
    return raw, row


def revoke_own_token(conn: sqlite3.Connection, *, token_id: str, owner_id: str) -> None:
    """Revoke a token the caller owns. Raises `LookupError` when the token is
    unknown *or* owned by someone else — the endpoint maps both to 404 so a
    caller can't probe other users' token ids."""
    row = conn.execute(
        "SELECT id, user_id FROM mcp_tokens WHERE id = ?", (token_id,)
    ).fetchone()
    if row is None or row["user_id"] != owner_id:
        raise LookupError("token not found")
    revoke_token(conn, token_id)


def mint_token_for_user(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    name: str,
    scope: Scope,
) -> tuple[str, sqlite3.Row]:
    """Admin path: mint a token for any user, capping `scope` at that user's
    role. Raises `LookupError` (→ 404) when the user is unknown. Returns
    `(raw_token, token_row)`."""
    user = get_user(conn, user_id)
    if user is None:
        raise LookupError("user not found")
    capped = _clamp_scope(scope, user["role"])
    raw, token_id = issue_token(conn, user_id=user_id, name=name, scope=capped)
    row = require(get_token(conn, token_id), "token just issued")
    return raw, row


_USER_COLUMNS = (
    "id, type, email, name, role, status, oidc_issuer, created_at, last_login_at"
)


def list_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All users, oldest first."""
    return conn.execute(
        f"SELECT {_USER_COLUMNS} FROM users ORDER BY created_at ASC"
    ).fetchall()


def get_user(conn: sqlite3.Connection, user_id: str) -> sqlite3.Row | None:
    """A single user row by id, or None."""
    row: sqlite3.Row | None = conn.execute(
        f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return row


def update_user(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    role: Role | None = None,
    status: str | None = None,
    name: str | None = None,
) -> sqlite3.Row:
    """Apply an admin edit to a user and return the updated row. Only the
    supplied fields change. Enforced rules, in order:

    - unknown user → `LookupError` (endpoint maps to 404);
    - **last-admin guard**: demoting the sole remaining active admin off the
      admin role is refused with `ValueError("cannot demote the last admin")`
      (→ 400), so the surface can't lock itself out;
    - an out-of-range `status` → `ValueError("invalid status")` (→ 400)."""
    row = conn.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise LookupError("user not found")
    # Guard against the only admin demoting themselves and locking the
    # surface — at least one active admin must remain.
    if role and role != "admin" and row["role"] == "admin":
        n_admins = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND status = 'active'"
        ).fetchone()["n"]
        if n_admins <= 1:
            raise ValueError("cannot demote the last admin")
    if role is not None:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    if status is not None:
        if status not in ("active", "suspended"):
            raise ValueError("invalid status")
        conn.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))
    if name is not None:
        conn.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))
    return require(get_user(conn, user_id), "user just updated")


def list_invites(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Pending (unaccepted) invites, newest first."""
    return conn.execute(
        "SELECT id, email, role, token, created_at, expires_at "
        "FROM invites WHERE accepted_at IS NULL ORDER BY created_at DESC"
    ).fetchall()


def create_invite(
    conn: sqlite3.Connection, *, email: str, role: Role, invited_by: str
) -> sqlite3.Row:
    """Create an invite binding a normalized email to a role and return its
    row. The email is stripped and lowercased; the opaque token is generated
    here. Refuses an address the domain policy would keep out."""
    email = email.strip().lower()
    if not email_domain_allowed(email):
        raise ValueError(
            f"cannot invite {email}: the domain {_email_domain(email) or '(none)'} "
            "is not in MYCELIUM_ALLOWED_EMAIL_DOMAINS"
        )
    invite_id = str(uuid.uuid4())
    token = secrets.token_urlsafe(24)
    conn.execute(
        "INSERT INTO invites (id, email, role, token, invited_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (invite_id, email, role, token, invited_by, _now()),
    )
    row: sqlite3.Row | None = conn.execute(
        "SELECT id, email, role, token, created_at, expires_at FROM invites WHERE id = ?",
        (invite_id,),
    ).fetchone()
    return require(row, "invite just created")


def revoke_invite(conn: sqlite3.Connection, invite_id: str) -> None:
    """Delete a pending invite. No-op when the invite is already accepted or
    absent (matches the endpoint's idempotent DELETE)."""
    conn.execute(
        "DELETE FROM invites WHERE id = ? AND accepted_at IS NULL", (invite_id,)
    )


# --- OIDC user provisioning -------------------------------------------------
# Resolving an external OIDC identity to a `users` row is an auth-domain
# decision (invites, bootstrap admin, JIT domains) — the OIDC module only
# handles the protocol round-trip and hands the claims here.


def _jit_domains() -> frozenset[str]:
    """Email domains pre-registered for just-in-time provisioning.

    Read from `MYCELIUM_JIT_DOMAINS` — a comma-separated list, e.g.
    `example.com, internal.org`. Empty or unset means JIT is off and the
    server stays invite-only. Each entry is lowercased and a leading `@`
    is tolerated, so both `example.com` and `@example.com` work."""
    return _domain_list("MYCELIUM_JIT_DOMAINS")


def _jit_default_role() -> Role | None:
    """Role granted to JIT-provisioned users — `MYCELIUM_JIT_DEFAULT_ROLE`,
    defaulting to `reader`. Returns None for an unknown role name so the
    caller refuses to provision rather than guess a privilege level."""
    role = (os.environ.get("MYCELIUM_JIT_DEFAULT_ROLE") or "reader").strip().lower()
    if role == RETIRED_ASKER:
        logging.getLogger("mycelium.auth").warning(
            "MYCELIUM_JIT_DEFAULT_ROLE=asker is deprecated and grants reader; "
            "set it to reader"
        )
        return "reader"
    if not is_valid_role(role):
        logging.getLogger("mycelium.auth").error(
            "MYCELIUM_JIT_DEFAULT_ROLE=%r is not a valid role — refusing JIT "
            "provisioning. Valid roles: reader, drafter, writer, admin",
            role,
        )
        return None
    return role  # type: ignore[return-value]


def _consume_invite(conn: sqlite3.Connection, email: str) -> str | None:
    """Find an active (unaccepted, unexpired) invite for `email` and
    mark it consumed. Returns the granted role or None if no invite
    matched."""
    row = conn.execute(
        "SELECT id, role FROM invites "
        "WHERE LOWER(email) = LOWER(?) AND accepted_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY created_at ASC LIMIT 1",
        (email, _now()),
    ).fetchone()
    if row is None:
        return None
    role: str = row["role"]
    return role


def _accept_invite(conn: sqlite3.Connection, email: str, user_id: str) -> None:
    conn.execute(
        "UPDATE invites SET accepted_at = ?, accepted_by = ? "
        "WHERE LOWER(email) = LOWER(?) AND accepted_at IS NULL "
        "AND id = (SELECT id FROM invites "
        "          WHERE LOWER(email) = LOWER(?) AND accepted_at IS NULL "
        "          ORDER BY created_at ASC LIMIT 1)",
        (_now(), user_id, email, email),
    )


def _require_allowed_login_email(
    email: str | None, email_verified: bool, subject: str
) -> None:
    if allowed_email_domains() is None:
        return
    if not email or not email_verified:
        _log_domain_refusal("login", email, "no verified email")
        raise EmailDomainNotAllowed(subject)
    if not email_domain_allowed(email):
        _log_domain_refusal("login", email, "email domain not allowed")
        raise EmailDomainNotAllowed(subject)


def find_or_create_user(
    conn: sqlite3.Connection,
    *,
    issuer: str,
    subject: str,
    email: str | None,
    email_verified: bool,
    name: str | None,
) -> str | None:
    """Resolve an OIDC identity to a `users.id`. Returns the id, or
    None when the issuer/email combination isn't authorized (no prior
    invite, not the bootstrap admin, domain not pre-registered) — caller
    turns that into a 403.

    Sequence:
      1. (issuer, subject) match → return existing id. Update
         last_login_at.
      2. (email) match → bind the OIDC subject to the existing row.
         Useful when an admin pre-created a service account-ish row, or
         when a user logged in via a different issuer previously.
      3. Otherwise, check for an active invite or bootstrap-admin
         match. Either grants the corresponding role; both leave a new
         row in `users` with the OIDC subject bound.
      4. Failing those, just-in-time provision when the email domain is
         pre-registered (MYCELIUM_JIT_DOMAINS) — creates a new row with
         the configured default role.

    Steps 2-4 trust the email, so they need `email_verified`: with an open
    signup connection anyone can register someone else's address, and an
    unverified match would hand them that person's account, invite or the
    bootstrap admin.

    With `MYCELIUM_ALLOWED_EMAIL_DOMAINS` set, every step first needs a
    verified email in an allowed domain, and step 1 also the stored email
    that later requests are judged by; otherwise `EmailDomainNotAllowed` is
    raised before anything is written.

    Anything else: refuse.
    """
    _require_allowed_login_email(email, email_verified, subject)

    row = conn.execute(
        "SELECT id, type, email FROM users WHERE oidc_issuer = ? AND oidc_subject = ?",
        (issuer, subject),
    ).fetchone()
    if row is not None:
        if blocked_by_domain_policy(row["type"], row["email"]):
            _log_domain_refusal(
                f"login of user {row['id']}",
                row["email"],
                "stored email domain not allowed",
            )
            raise EmailDomainNotAllowed(subject)
        conn.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?",
            (_now(), row["id"]),
        )
        user_id: str = row["id"]
        return user_id

    if not email or not email_verified:
        return None
    email = email.lower().strip()

    row = conn.execute(
        "SELECT id, oidc_issuer FROM users WHERE LOWER(email) = ?",
        (email,),
    ).fetchone()
    if row is not None:
        # Bind the OIDC subject to an existing row that didn't have one
        # (or migrate it to a new issuer). Don't overwrite a subject
        # belonging to a *different* issuer silently — that's a sign of
        # account confusion, treat as unauthorized.
        if row["oidc_issuer"] not in (None, issuer):
            return None
        conn.execute(
            "UPDATE users SET oidc_issuer = ?, oidc_subject = ?, last_login_at = ? "
            "WHERE id = ?",
            (issuer, subject, _now(), row["id"]),
        )
        user_id = row["id"]
        return user_id

    invited_role = _consume_invite(conn, email)
    bootstrap_email = (
        (os.environ.get("MYCELIUM_BOOTSTRAP_ADMIN_EMAIL") or "").lower().strip()
    )
    is_bootstrap = (
        bool(bootstrap_email)
        and email == bootstrap_email
        and (
            conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE role = 'admin'"
            ).fetchone()["n"]
            == 0
        )
    )

    # Just-in-time provisioning: a login with no invite and no bootstrap
    # match is still authorized if its email domain is pre-registered.
    # Acts like a self-service invite — the user is created with the
    # configured default role. Off unless MYCELIUM_JIT_DOMAINS is set.
    jit_role: Role | None = None
    if invited_role is None and not is_bootstrap:
        domain = email.rpartition("@")[2]
        if domain and domain in _jit_domains():
            jit_role = _jit_default_role()

    if is_bootstrap:
        role = "admin"
    elif invited_role is not None:
        role = invited_role
    elif jit_role is not None:
        role = jit_role
    else:
        return None

    user_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO users "
        "(id, type, email, name, role, status, oidc_issuer, oidc_subject, created_at, last_login_at) "
        "VALUES (?, 'human', ?, ?, ?, 'active', ?, ?, ?, ?)",
        (
            user_id,
            email,
            name or email,
            role,
            issuer,
            subject,
            _now(),
            _now(),
        ),
    )
    if invited_role is not None:
        _accept_invite(conn, email, user_id)
    if jit_role is not None:
        logging.getLogger("mycelium.auth").info(
            "JIT-provisioned user email=%s role=%s (pre-registered domain)",
            email,
            role,
        )
    return user_id
