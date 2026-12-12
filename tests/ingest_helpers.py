"""Fakes and input builders for tests that drive the ingest loop."""

import json

import model_fakes
from model_fakes import _message, _tool_use


class FakeSubstrate(model_fakes.FakeSubstrate):
    #: The read surface the loop expects: vocab tools + reconcile/adjacency reads.
    tool_names = (
        "list_statement_kinds",
        "list_link_types",
        "list_entity_link_types",
        "search_statements",
        "search_statements",
        "grep_statements",
        "discover_facts",
        "find_duplicates",
        "get_statements",
    )


class FakeEmitter:
    """Records the created draft + queued ops in memory. Mirrors
    InProcessDraftEmitter's contract without a DB."""

    def __init__(self, valid_kinds: set[str] | None = None):
        self._valid = valid_kinds if valid_kinds is not None else set(_DEFAULT_KINDS)
        self.created: list[str | None] = []
        self.queued: list[tuple[str, str, dict]] = []  # (draft_id, kind, payload)
        self.submitted: list[str] = []
        self._n = 0

    def valid_kinds(self) -> set[str]:
        return set(self._valid)

    def allowed_keys(self, kind: str) -> set[str]:
        # The real emitter's answer, so the unexpected-key filter is exercised
        # against real signatures.
        from mycelium import server
        from mycelium.ingest.draft import InProcessDraftEmitter

        return InProcessDraftEmitter(server).allowed_keys(kind)

    def create(
        self,
        *,
        title: str | None,
        kind: str,
        payload: dict,
        source_text: str | None = None,
    ) -> tuple[str, int]:
        draft_id = f"drf_{self._n + 1}"
        seq = self.add_op(draft_id, kind, payload, source_text=source_text)
        self._n += 1
        self.created.append(title)
        return draft_id, seq

    def add_op(
        self, draft_id: str, kind: str, payload: dict, *, source_text: str | None = None
    ) -> int:
        # mirror InProcessDraftEmitter: drop None-valued keys at queue time
        clean = {k: v for k, v in payload.items() if v is not None}
        self.queued.append((draft_id, kind, clean))
        return len(self.queued)

    def submit_aliases(self, draft_id: str) -> None:
        self.submitted.append(draft_id)


_DEFAULT_KINDS = {
    "upsert_statement",
    "upsert_statements",
    "upsert_entity",
    "add_links",
    "add_entity_links",
    "patch_statement",
    "replace_text",
    "merge_statements",
    "search_statements",  # also a registered tool name
}


def _op(op: str, payload: dict, rationale: str = "because", targets=None) -> dict:
    return {
        "op": op,
        "payload_json": json.dumps(payload),
        "rationale": rationale,
        "targets_existing": list(targets or []),
    }


def _ledger_row(
    candidate, classification, matched=None, considered=None, note=""
) -> dict:
    return {
        "candidate": candidate,
        "classification": classification,
        "matched_against": list(matched or []),
        "link_candidates_considered": list(considered or []),
        "note": note,
    }


def _emit_input(ops=None, ledger=None, flagged=None, skipped=None) -> dict:
    return {
        "ops": list(ops or []),
        "ledger": list(ledger or []),
        "flagged": list(flagged or []),
        "skipped_duplicates": list(skipped or []),
    }


def _good_new_op_emit():
    """A well-formed emit: one NEW upsert_statement with a complete ledger."""
    return _emit_input(
        ops=[
            _op(
                "upsert_statement",
                {"kind": "event", "text": "an invite is submitted", "links": []},
                targets=["stm_99"],
            )
        ],
        ledger=[
            _ledger_row(
                "an invite is submitted",
                "new",
                matched=["stm_99"],
                considered=["stm_99"],
                note="links to invite flow",
            )
        ],
    )


def _reconcile_then_adjacency():
    """Two read turns that satisfy the floor (reconcile + adjacency)."""
    return [
        _message([_tool_use("discover_facts", {"texts": ["an invite is submitted"]})]),
        _message([_tool_use("search_statements", {"query": "invite"})]),
    ]
