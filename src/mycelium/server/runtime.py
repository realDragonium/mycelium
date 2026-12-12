"""The server's live runtime state and the accessors every tool reads it through.

`init` builds the `AppContext` and stores it in `ctx`; nothing else
assigns it. The connection accessors don't read `ctx` at all: each store keeps
its own per-thread connection, and these are the one name each tool calls to get
this thread's.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import auth, store, vector
from ..app_context import AppContext
from ..layout_baker import LayoutBaker

#: The live application context — vector indexes, data dir, layout baker.
#: Built whole by `init`; every accessor below reads through it.
ctx: AppContext | None = None


def context() -> AppContext:
    """This process's application context. Built by `init`; raises if
    reached before the server is initialized."""
    if ctx is None:
        raise RuntimeError("server not initialized (call init)")
    return ctx


def db() -> sqlite3.Connection:
    """This thread's substrate connection (see `store.substrate_connection`).

    Each request thread reads/writes its own connection, so a reader never
    sees another in-flight request's uncommitted rows; writers serialize
    through `store.transaction()`."""
    return store.substrate_connection()


def auth_db() -> sqlite3.Connection:
    """This thread's auth connection (see `auth_store.connection`).

    Configured by `init`; each thread reopens lazily against the auth file.
    Raises if reached before the server is initialized."""
    from .. import auth_store

    return auth_store.connection()


def drafts_db() -> sqlite3.Connection:
    """This thread's drafts connection (see `drafts_store.connection`).

    Configured by `init`; each thread reopens lazily against the drafts file.
    Raises if reached before the server is initialized."""
    from .. import drafts_store

    return drafts_store.connection()


def prompts_db() -> sqlite3.Connection:
    """This thread's prompt-texts connection (see `prompt_store.connection`).

    Configured by `init`; each thread reopens lazily against the prompts file.
    Raises if reached before the server is initialized."""
    from .. import prompt_store

    return prompt_store.connection()


def idx() -> vector.Index:
    """The statement vector index. Loaded by `init`; raises if reached
    before the server is initialized. Inside an audience scope it ranks only
    the statements that audience may see."""
    from .. import audience_scope  # local import: the scope imports the store

    scope = audience_scope.active()
    index = context().index
    return index if scope is None else index.restricted(scope.vector_ids)


def idx_path() -> Path:
    """On-disk path the statement index persists to (set by `init`)."""
    return context().index_path


def name_idx() -> vector.Index:
    """The entity-name vector index. Loaded by `init`; raises if reached
    before the server is initialized."""
    return context().name_index


def name_idx_path() -> Path:
    """On-disk path the name index persists to (set by `init`)."""
    return context().name_index_path


def baker() -> LayoutBaker:
    """The entity-layout baker for this substrate. Built by `init`; raises
    if reached before the server is initialized."""
    return context().layout_baker


def caller() -> auth.Principal:
    """Who is calling. Local stdio has no principal and acts as the local
    admin, as every tool's role gate already lets it."""
    return auth.current_principal.get() or auth.LOCAL_ADMIN
