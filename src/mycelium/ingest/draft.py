"""The no-live-write keystone.

`ingest` turns text into a *reviewable draft*, never a live substrate write.
This module is the single seam through which a draft is created and ops are
queued — and it does so exclusively via `drafts_store`, which touches only the
drafts DB. It imports **no** substrate write tool and **never** touches
`server._db()`.

That is the structural guarantee: the inner model is handed read tools plus one
terminal `emit_draft` tool and never sees a write tool; the only write path in
the whole package is `drafts_store.create_draft` / `add_op` against this
thread's drafts connection (`server._drafts_db()`), reached only through here.
A draft is only ever created together with its first op, in one transaction,
so no run can leave an empty draft behind.
Alias suggestions also read existing names and statements to capture review
preconditions; they never invoke a substrate write.

A draft op's `kind` is the substrate write-tool function name; its payload is
that tool's kwargs with None-valued keys dropped. The kind is validated against
`valid_kinds()` (the live `server.TOOLS` registry plus the non-replaying
`alias_suggestion` record) before anything is queued —
validation can't be deferred to the model, because a bad kind would only fail
at curator replay time.
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol

from pydantic import JsonValue

from .. import drafts_store, store


class RegistryError(RuntimeError):
    """The emitter cannot say what a registered draft op accepts."""


class DraftEmitter(Protocol):
    """The seam the loop depends on for the (only) write path. Injectable so
    the loop is exercisable with a plain fake — no server, no DB."""

    def valid_kinds(self) -> set[str]: ...

    def allowed_keys(self, kind: str) -> set[str]: ...

    def create(
        self,
        *,
        title: str | None,
        kind: str,
        payload: dict[str, JsonValue],
        source_text: str | None = None,
    ) -> tuple[str, int]: ...

    def add_op(
        self,
        draft_id: str,
        kind: str,
        payload: dict[str, JsonValue],
        *,
        source_text: str | None = None,
    ) -> int: ...

    def submit_aliases(self, draft_id: str) -> None: ...


class InProcessDraftEmitter:
    """Creates a draft and queues ops in the live drafts DB, in-process.

    `server_module` is injectable so tests can supply a stub; in production it
    is `mycelium.server` (it must be `init()`-ialised, so `_drafts_db()`
    returns this thread's live drafts connection).
    """

    def __init__(self, server_module: Any | None = None) -> None:
        self._server = server_module or importlib.import_module("mycelium.server")

    def valid_kinds(self) -> set[str]:
        """The registered substrate tool function names. A draft op's kind must
        be one of these or curator replay can never run it."""
        return {getattr(w, "__name__", "") for w in self._server.TOOLS} | {
            "alias_suggestion"
        }

    def allowed_keys(self, kind: str) -> set[str]:
        """The kwarg names the real `kind` tool accepts at curator replay.

        Sourced from `server._ORIG_SIGNATURES`, which holds each tool's
        PRE-draft-splice signature, so the injected `draft_id` is already
        excluded. The curator replays an op as `wrapper(**payload)` with ZERO
        key filtering, so any payload key NOT in this set raises a TypeError and
        aborts the whole all-or-nothing draft — the loop uses this to reject
        such ops before they are queued.

        A registered kind without a signature is a broken registry, so it
        raises: the loop could not tell which keys replay would accept."""
        if kind == "alias_suggestion":
            from ..alias_suggestions import Proposal

            return set(Proposal.model_fields)
        signature = self._server._ORIG_SIGNATURES.get(kind)
        if signature is None:
            raise RegistryError(f"draft op '{kind}' has no registered signature")
        return set(signature.parameters)

    def create(
        self,
        *,
        title: str | None,
        kind: str,
        payload: dict[str, JsonValue],
        source_text: str | None = None,
    ) -> tuple[str, int]:
        """Open a draft holding its first op; returns the draft id and the
        op's seq. If the op can't be queued, no draft is left behind."""
        conn = self._server._drafts_db()
        with store.transaction(conn):
            draft_id = drafts_store.create_draft(
                conn,
                created_by=None,
                session_id=None,
                title=title,
            )
            seq = self.add_op(draft_id, kind, payload, source_text=source_text)
        return draft_id, seq

    def add_op(
        self,
        draft_id: str,
        kind: str,
        payload: dict[str, JsonValue],
        *,
        source_text: str | None = None,
    ) -> int:
        # A null `system` clears it, so it is kept; other nulls mean omitted.
        clean = {k: v for k, v in payload.items() if v is not None or k == "system"}
        if kind == "alias_suggestion":
            from ..alias_suggestions import Proposal, prepare

            proposal = Proposal.model_validate(clean)
            source = source_text
            if proposal.statement_id is not None:
                row = store.get_statement(self._server._db(), proposal.statement_id)
                if row is None:
                    raise ValueError("Supporting statement not found.")
                source = row["text"]
            if source is None:
                raise ValueError("Alias suggestions require their actual source text.")
            clean = prepare(self._server._db(), proposal, source).model_dump(
                mode="json"
            )
        conn = self._server._drafts_db()
        with store.transaction(conn):
            return drafts_store.add_op(
                conn,
                draft_id=draft_id,
                kind=kind,
                payload=clean,
                created_by=None,
            )

    def submit_aliases(self, draft_id: str) -> None:
        """Submit a draft of alias suggestions for configured review."""
        conn = self._server._drafts_db()
        with store.transaction(conn):
            drafts_store.set_submitted(conn, draft_id)
        from .. import draft_review_runs

        draft_review_runs.on_submitted(draft_id)
