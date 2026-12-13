"""The discriminated output contract for `ingest`.

`run_ingest` returns exactly one of `DraftCreated | NothingToIngest`. These are
the caller-facing shapes; the inner model fills the `emit_draft` *tool* schema
(see `tools.py`), which deterministic code validates and maps onto these
models, attaching the machine-readable `trace`.

The op vocabulary (`OpKind`) is the set of substrate *write*-tool function
names and the non-replaying `alias_suggestion` record a draft op may carry — but `ingest` itself never calls those tools. It
queues ops into a draft via `drafts_store`; a curator's all-or-nothing replay
is the only thing that ever runs them live (see `draft.py`).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, JsonValue

#: The substrate mutation tools a draft op may target. A draft op's `kind` is
#: one of these function names, or a human-reviewed alias suggestion.
OpKind = Literal[
    "upsert_statement",
    "upsert_statements",
    "upsert_entity",
    "add_links",
    "add_entity_links",
    "patch_statement",
    "replace_text",
    "merge_statements",
    "alias_suggestion",
]


class ProposedOp(BaseModel):
    #: The substrate write-tool function name this op replays as.
    op: OpKind
    #: The tool's kwargs (None-valued keys dropped at queue time).
    payload: dict[str, JsonValue]
    #: Why this op — for a REFINEMENT, the old->new change goes here.
    rationale: str
    #: Existing statement/entity ids this op targets or links to (provenance).
    targets_existing: list[str] = Field(default_factory=list)


class DraftCreated(BaseModel):
    outcome: Literal["draft_created"] = "draft_created"
    #: the queued draft id ("drf_…") in the drafts DB. When the run proposed
    #: only alias suggestions, this is their draft.
    draft_id: str
    #: the separate, already-submitted draft of alias suggestions, each awaiting
    #: an individual human decision in Names & aliases.
    alias_draft_id: str | None = None
    #: ops that passed validation and were queued.
    ops: list[ProposedOp] = Field(default_factory=list)
    #: contradictions + ops that failed hard validation (with reason).
    flagged: list[str] = Field(default_factory=list)
    #: candidates skipped as duplicates, each "candidate :: existing_id".
    skipped_duplicates: list[str] = Field(default_factory=list)
    #: tool calls + args, op count, latency, tokens, candidate ledger.
    trace: dict[str, object] = Field(default_factory=dict)


class NothingToIngest(BaseModel):
    outcome: Literal["nothing_to_ingest"] = "nothing_to_ingest"
    #: why no draft was created (all duplicates / nothing extractable /
    #: degraded).
    reason: str
    trace: dict[str, object] = Field(default_factory=dict)


IngestResult = DraftCreated | NothingToIngest


class ExtractionSummary(BaseModel):
    proposed: int
    compared: int
    duplicates: int
    warnings: dict[str, int]


def summarize(result: IngestResult) -> ExtractionSummary:
    """Keep useful counts without copying source excerpts or provider errors."""
    from collections import Counter

    trace = result.trace
    warnings: Counter[str] = Counter()
    flags = result.flagged if isinstance(result, DraftCreated) else trace.get("flagged")
    if isinstance(flags, list):
        for flag in flags:
            if not isinstance(flag, str):
                continue
            if flag.startswith("edge dropped"):
                warnings["Relationship dropped during direction checks"] += 1
            elif "draft store error" in flag:
                warnings["Change could not be saved to the draft"] += 1
            elif "dropped" in flag:
                warnings["Proposed change failed validation"] += 1
            elif "left unsubmitted" in flag:
                warnings["Alias suggestions need manual submission"] += 1
            else:
                warnings["Extraction flagged a potential issue for review"] += 1
    gaps = trace.get("gaps")
    if isinstance(gaps, list) and gaps:
        warnings["Candidate left unprocessed"] = len(gaps)
    if trace.get("degraded"):
        warnings["Extraction ended early"] += 1
    ledger = trace.get("candidate_ledger")
    compared: set[str] = set()
    if isinstance(ledger, list):
        for row in ledger:
            if isinstance(row, dict) and isinstance(
                ids := row.get("matched_against"), list
            ):
                compared.update(i for i in ids if isinstance(i, str))
    duplicates = (
        result.skipped_duplicates
        if isinstance(result, DraftCreated)
        else trace.get("skipped_duplicates")
    )
    return ExtractionSummary(
        proposed=len(result.ops) if isinstance(result, DraftCreated) else 0,
        compared=len(compared),
        duplicates=len(duplicates) if isinstance(duplicates, list) else 0,
        warnings=dict(warnings),
    )
