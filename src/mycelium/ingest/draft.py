"""Ingest queues proposed operations in the drafts database. Only a
curator's approval replays them. Creating a draft and adding its first
operation share a transaction so a failed first write leaves no empty draft.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import JsonValue

from .. import drafts_store, store


class RegistryError(RuntimeError):
    """The emitter cannot say what a registered draft op accepts."""


class DraftEmitter(Protocol):
    """The seam the loop depends on for the (only) write path. Injectable so
    the loop is exercisable with a plain fake — no server, no DB."""

    def allowed_keys(self, kind: str) -> set[str] | None: ...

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
    def __init__(self, run_id: str | None = None) -> None:
        self.run_id = run_id

    def allowed_keys(self, kind: str) -> set[str] | None:
        """The draft write's parameters before the wrapper adds draft_id."""
        from ..server.registry import _ORIG_SIGNATURES, TOOLS

        if kind == drafts_store.ALIAS_SUGGESTION_KIND:
            from ..alias_suggestions import Proposal

            return set(Proposal.model_fields)
        signature = _ORIG_SIGNATURES.get(kind)
        if signature is not None:
            return set(signature.parameters)
        if any(tool.__name__ == kind for tool in TOOLS):
            raise RegistryError(f"draft op '{kind}' has no registered signature")
        return None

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
        conn = drafts_store.connection()
        with store.transaction(conn):
            draft_id = drafts_store.create_draft(
                conn,
                created_by=None,
                session_id=None,
                title=title,
            )
            seq = self.add_op(draft_id, kind, payload, source_text=source_text)
            if self.run_id is not None:
                # The first op and its receipt must survive a restart together.
                column = (
                    "alias_draft_id"
                    if kind == drafts_store.ALIAS_SUGGESTION_KIND
                    else "draft_id"
                )
                receipt = conn.execute(
                    f"UPDATE ingest_runs SET {column} = ? WHERE id = ? AND {column} IS NULL",
                    (draft_id, self.run_id),
                )
                if not receipt.rowcount:
                    raise ValueError("This ingestion cannot create another draft.")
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
                row = store.get_statement(
                    store.substrate_connection(), proposal.statement_id
                )
                if row is None:
                    raise ValueError("Supporting statement not found.")
                source = row["text"]
            if source is None:
                raise ValueError("Alias suggestions require their actual source text.")
            clean = prepare(store.substrate_connection(), proposal, source).model_dump(
                mode="json"
            )
        conn = drafts_store.connection()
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
        conn = drafts_store.connection()
        with store.transaction(conn):
            drafts_store.set_submitted(conn, draft_id)
        from .. import draft_review_runs

        draft_review_runs.on_submitted(draft_id)
