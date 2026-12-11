"""What the ingest loop accepts from an `emit_draft`.

Two checks, both over the parsed rows alone: whether the run may emit yet (the
reads it made and the ledger it handed in), and which of its operations may be
queued, normalised so that a curator's replay accepts them. Neither reads run
state nor writes anything; `loop.py` decides what to do with each answer.
"""

from __future__ import annotations

import re
from typing import TypedDict, get_args

from pydantic import JsonValue

from .. import when_expression
from .draft import DraftEmitter
from .schema import OpKind, ProposedOp
from .tools import EmittedOp, LedgerRow

#: Reconcile reads — at least one must have happened before emit is accepted.
#: Each takes the candidate's text; `find_duplicates` audits the whole corpus
#: instead, so calling it checks nothing about the candidates.
_RECONCILE_TOOLS = frozenset({"discover_facts", "search_statements"})
#: Adjacency searches — at least one must have happened before emit is accepted.
_ADJACENCY_TOOLS = frozenset({"search_statements", "grep_statements"})

#: The valid OpKind set, for fast membership checks.
_OP_KINDS: frozenset[str] = frozenset(get_args(OpKind))

#: Per-op required keys for the kinds with mandatory args. Missing one is a hard
#: validation failure (the op is flagged, not queued) — never a throw.
_REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "upsert_statement": ("kind", "text"),
    "upsert_statements": ("statements",),
    "upsert_entity": ("name", "description"),
    "add_links": ("links",),
    "add_entity_links": ("links",),
    "patch_statement": ("id",),
    "replace_text": ("id", "text"),
    "merge_statements": ("from_id", "into_id"),
}

#: The classifications a ledger row in the trace may carry.
_CLASSIFICATIONS = frozenset(
    {"new", "duplicate", "refinement", "contradiction", "unphraseable", "unprocessed"}
)


# --------------------------------------------------------------------------- #
# Operations
# --------------------------------------------------------------------------- #


def validate_op(
    op: EmittedOp,
    idx: int,
    valid_kinds: set[str],
    flagged: list[str],
    emitter: DraftEmitter,
) -> ProposedOp | None:
    """Hard-validate one op. Returns a `ProposedOp` to queue, or None after
    appending a reason to `flagged`. A bad op is flagged, never raised."""
    kind = op["op"]
    payload = op["payload"]
    rationale = op["rationale"]

    if kind not in _OP_KINDS:
        flagged.append(f"op[{idx}] dropped: '{kind}' is not a known draft op kind")
        return None
    if kind not in valid_kinds:
        flagged.append(
            f"op[{idx}] dropped: '{kind}' is not a registered substrate tool "
            "(curator replay could never run it)"
        )
        return None

    # A required key that is PRESENT-but-None is as fatal as a missing one: the
    # emitter drops None-valued keys before queueing, so the real tool would
    # raise "missing a required argument" at replay. Treat both as missing. Runs
    # BEFORE the mentions/links normalization, which is why mentions/links are
    # deliberately NOT in _REQUIRED_KEYS — they still normalize to [] below.
    missing = [k for k in _REQUIRED_KEYS.get(kind, ()) if payload.get(k) is None]
    if missing:
        flagged.append(f"op[{idx}] ({kind}) dropped: missing required key(s) {missing}")
        return None

    # Inner-shape validation + replay-safe normalization. The real tools do NO
    # validation at curator replay (the curator's all-or-nothing replay calls
    # wrapper(**payload) directly), so this is the only guard against a payload
    # that explodes at replay.
    payload, rationale, dropped = _normalize_and_check(
        kind, payload, rationale, flagged, idx
    )
    if dropped:
        return None

    # Unexpected top-level keys the real tool does not accept. The curator
    # replays as wrapper(**payload) with ZERO key filtering, so a plausible-but-
    # wrong key (e.g. patch_statement with 'links', merge_statements with
    # 'reason') would raise "unexpected keyword argument" and abort the whole
    # all-or-nothing draft. allowed_keys() comes through the emitter seam (the
    # real tool's PRE-draft-splice signature, draft_id already excluded). Flag-
    # and-skip the WHOLE op rather than silently strip a half-understood payload.
    extra = set(payload) - emitter.allowed_keys(kind)
    if extra:
        flagged.append(
            f"op[{idx}] ({kind}) dropped: unexpected key(s) {sorted(extra)} "
            "the tool does not accept (would TypeError at replay)"
        )
        return None

    # Phrasing pre-validation for statement-text ops. The curator's all-or-
    # nothing replay runs the real phrasing.check; pre-running it here lets us
    # set allow_phrasing_violations rather than have the whole draft rejected at
    # review time. We never silently drop the op.
    payload, rationale = _prevalidate_phrasing(kind, payload, rationale, flagged, idx)

    return ProposedOp.model_validate(
        {
            "op": kind,
            "payload": payload,
            "rationale": rationale,
            "targets_existing": op["targets_existing"],
        }
    )


#: The wholesale-upsert advisory appended to a refinement upsert_statement's
#: rationale when it omits links (the real tool replaces the outgoing-link set).
_WHOLESALE_NOTE = (
    " [note: upsert_statement with an id wholesale-REPLACES outgoing links; "
    "prefer patch_statement/replace_text for a partial refinement]"
)


def _normalize_and_check(
    kind: str,
    payload: dict[str, JsonValue],
    rationale: str,
    flagged: list[str],
    idx: int,
) -> tuple[dict[str, JsonValue], str, bool]:
    """Replay-safe normalization + lightweight inner-shape checks for the kinds
    whose real tool would otherwise explode at curator replay. Returns
    (payload, rationale, dropped). `dropped is True` means flag-and-skip (a
    reason was already appended to `flagged`); never throws.

    - upsert_statement: `links` is REQUIRED by the real tool with no default.
      Normalize a missing/None value to []. `mentions` are derived from text,
      not asserted — drop any the model proposes. If the op carries an id (a
      refinement/wholesale upsert) and links were absent, warn in the rationale
      that a wholesale upsert replaces the link set — but still queue it.
    - upsert_statements: statements must be a non-empty list of items each with
      kind & text; normalize each item's missing links to [] and drop any
      proposed mentions.
    - add_links: links must be a non-empty list of {from_id, to_id, link_type}.
    - add_entity_links: links must be a non-empty list of
      {from_entity_id, to_entity_id, link_type} (NOT from_id/to_id).
    """
    if kind == "upsert_statement":
        had_links = payload.get("links") is not None
        normalized = dict(payload)
        normalized.pop("mentions", None)  # derived from text, never asserted
        normalized.pop("strict_mentions", None)
        if not had_links:
            normalized["links"] = []
        if payload.get("id") is not None and not had_links:
            rationale = (rationale + _WHOLESALE_NOTE).strip()
        return normalized, rationale, False

    if kind == "upsert_statements":
        stmts = payload.get("statements")
        if not isinstance(stmts, list) or not stmts:
            flagged.append(
                f"op[{idx}] (upsert_statements) dropped: 'statements' must be a "
                "non-empty list"
            )
            return payload, rationale, True
        new_stmts: list[JsonValue] = []
        for j, s in enumerate(stmts):
            if not isinstance(s, dict) or "kind" not in s or "text" not in s:
                flagged.append(
                    f"op[{idx}] (upsert_statements) dropped: statements[{j}] must "
                    "be an object with 'kind' and 'text'"
                )
                return payload, rationale, True
            item = dict(s)
            item.pop("mentions", None)  # derived from text, never asserted
            if item.get("links") is None:
                item["links"] = []
            new_stmts.append(item)
        return {**payload, "statements": new_stmts}, rationale, False

    if kind == "add_links":
        offending = _check_edges(
            payload.get("links"), ("from_id", "to_id", "link_type")
        )
        if offending is not None:
            flagged.append(f"op[{idx}] (add_links) dropped: {offending}")
            return payload, rationale, True
        from ..link_authoring import reject_entity_statement_additions

        try:
            reject_entity_statement_additions(payload.get("links"))
            _validate_statement_link_references(payload.get("links"))
        except ValueError as ex:
            flagged.append(f"op[{idx}] (add_links) dropped: {ex}")
            return payload, rationale, True
        return payload, rationale, False

    if kind == "add_entity_links":
        offending = _check_edges(
            payload.get("links"), ("from_entity_id", "to_entity_id", "link_type")
        )
        if offending is not None:
            flagged.append(f"op[{idx}] (add_entity_links) dropped: {offending}")
            return payload, rationale, True
        return payload, rationale, False

    return payload, rationale, False


def _validate_statement_link_references(links: object) -> None:
    if not isinstance(links, list):
        raise ValueError("links must be a list")
    for index, edge in enumerate(links):
        if not isinstance(edge, dict):
            raise ValueError(f"links[{index}] must be an object")
        references: list[object] = [edge.get("from_id"), edge.get("to_id")]
        if "when" in edge:
            expression = edge["when"]
            when_expression.validate(expression)
            references.extend(when_expression.leaves(expression))
        for reference in references:
            if not isinstance(reference, str) or not re.fullmatch(
                r"stm_.+|@\d+:\d+", reference
            ):
                raise ValueError(
                    f"links[{index}] reference {reference!r} must be a statement ID "
                    "(stm_…) or draft statement result (@seq:index)"
                )


def _check_edges(links: JsonValue, required: tuple[str, ...]) -> str | None:
    """Return None if `links` is a non-empty list of edges each carrying every
    key in `required`, else a human-readable reason string."""
    if not isinstance(links, list) or not links:
        return "'links' must be a non-empty list"
    for j, edge in enumerate(links):
        if not isinstance(edge, dict):
            return f"links[{j}] is not an object"
        missing = [k for k in required if k not in edge]
        if missing:
            return f"links[{j}] missing required key(s) {missing}"
    return None


def _prevalidate_phrasing(
    kind: str,
    payload: dict[str, JsonValue],
    rationale: str,
    flagged: list[str],
    idx: int,
) -> tuple[dict[str, JsonValue], str]:
    """For statement-text ops, run phrasing.check; on violations set
    allow_phrasing_violations and record it (never drop the op)."""
    from .. import phrasing

    if kind == "upsert_statement":
        text = payload.get("text")
        skind = payload.get("kind") or "event"
        if isinstance(text, str) and text:
            violations = phrasing.check(text, kind=str(skind))
            if violations:
                cats = sorted({v.get("category", "?") for v in violations})
                payload = {**payload, "allow_phrasing_violations": True}
                note = (
                    f" [phrasing: allow_phrasing_violations set; violations {cats} — "
                    "reviewer should re-phrase if possible]"
                )
                rationale = (rationale + note).strip()
                flagged.append(
                    f"op[{idx}] (upsert_statement) phrasing violations {cats}; "
                    "allow_phrasing_violations set — prefer rephrasing at review"
                )
        return payload, rationale

    if kind == "upsert_statements":
        stmts = payload.get("statements")
        if isinstance(stmts, list):
            new_stmts: list[JsonValue] = []
            changed = False
            for j, s in enumerate(stmts):
                if not isinstance(s, dict):
                    new_stmts.append(s)
                    continue
                text = s.get("text")
                skind = s.get("kind") or "event"
                if isinstance(text, str) and text:
                    violations = phrasing.check(text, kind=str(skind))
                    if violations:
                        cats = sorted({v.get("category", "?") for v in violations})
                        s = {**s, "allow_phrasing_violations": True}
                        changed = True
                        flagged.append(
                            f"op[{idx}].statements[{j}] phrasing violations {cats}; "
                            "allow_phrasing_violations set"
                        )
                new_stmts.append(s)
            if changed:
                payload = {**payload, "statements": new_stmts}
                rationale = (
                    rationale
                    + " [phrasing: allow_phrasing_violations set on some items]"
                ).strip()
        return payload, rationale

    return payload, rationale


# --------------------------------------------------------------------------- #
# Floor + ledger checks
# --------------------------------------------------------------------------- #


class Floor(TypedDict):
    reconcile_reads: int
    adjacency_reads: int
    satisfied: bool


def floor_state(reads_after_vocab: list[str]) -> Floor:
    """The structural anti-premature-closure floor.

    Mirrors ask/loop.py:_floor_state. `_RECONCILE_TOOLS` and `_ADJACENCY_TOOLS`
    overlap on search_statements, so a single search would
    otherwise satisfy both halves at once. As ask does, the adjacency read must
    be a DISTINCT, non-first post-vocab move: at least one reconcile-class read
    AND at least one adjacency-class read counted only from index >= 1 (i.e. the
    model reconciled, then came back and searched for adjacent statements). This
    requires at least two post-vocab reads.
    """
    reconcile = sum(1 for n in reads_after_vocab if n in _RECONCILE_TOOLS)
    adjacency = sum(
        1
        for i in range(1, len(reads_after_vocab))
        if reads_after_vocab[i] in _ADJACENCY_TOOLS
    )
    return {
        "reconcile_reads": reconcile,
        "adjacency_reads": adjacency,
        "satisfied": reconcile >= 1 and adjacency >= 1,
    }


#: Op kinds that create or change a statement's text and therefore require a
#: backing new/refinement ledger row (the anti-closure coverage check).
_STATEMENT_OPS: frozenset[str] = frozenset(
    {"upsert_statement", "patch_statement", "replace_text"}
)


def _statement_op_count(ops: list[EmittedOp]) -> int:
    """Count statement-creating/refining ops the ledger must back. An
    `upsert_statements` op contributes one per item in its statements list."""
    count = 0
    for op in ops:
        kind = op["op"]
        if kind in _STATEMENT_OPS:
            count += 1
        elif kind == "upsert_statements":
            stmts = op["payload"].get("statements")
            count += len(stmts) if isinstance(stmts, list) else 1
    return count


def coverage_unmet(ops: list[EmittedOp], ledger: list[LedgerRow]) -> str | None:
    """Anti-closure coverage: every statement-creating op must have a backing
    new/refinement ledger row. Count-based (no text matching). Returns a reason
    string when coverage is unmet, else None."""
    needed = _statement_op_count(ops)
    backing = sum(1 for r in ledger if r["classification"] in ("new", "refinement"))
    if needed > backing:
        return (
            f"{needed} statement-creating op(s) but only {backing} new/refinement "
            "ledger row(s) — each statement op needs a backing reconcile row"
        )
    return None


def ledger_unmet(ledger: list[LedgerRow]) -> list[str]:
    """Per-candidate ledger validation for NEW/REFINEMENT rows. Returns the list
    of offending candidate descriptions (empty means well-formed)."""
    offenders: list[str] = []
    for row in ledger:
        if row["classification"] not in ("new", "refinement"):
            continue
        if not row["matched_against"]:
            offenders.append(f"{row['candidate']} (no matched_against)")
            continue
        if not row["link_candidates_considered"] and not row["note"].strip():
            offenders.append(
                f"{row['candidate']} (no link_candidates_considered and no note)"
            )
    return offenders


def floor_detail(floor: Floor, unmet: list[str]) -> str:
    parts = [
        f"So far: {floor['reconcile_reads']} reconcile read(s) and "
        f"{floor['adjacency_reads']} adjacency search(es) after the vocab fetch."
    ]
    if unmet:
        shown = ", ".join(unmet[:5])
        parts.append(f"These NEW/REFINEMENT ledger rows are under-supported: {shown}.")
    return " ".join(parts)


def ledger_empty_or_all_duplicate(ledger: list[LedgerRow]) -> bool:
    if not ledger:
        return True
    return all(r["classification"] == "duplicate" for r in ledger)


def normalize_ledger_row(row: LedgerRow) -> LedgerRow:
    """The row as the trace records it: a classification the ledger does not
    know reads as unprocessed."""
    if row["classification"] in _CLASSIFICATIONS:
        return row
    return {**row, "classification": "unprocessed"}
