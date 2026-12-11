"""The docgen trace: one complete, machine-readable JSON record per run.

Same discipline as its siblings — every tool call with its args and result
size, op count, model, latency, tokens — but what is being scored here
is *whether the document was grounded*, so the record carries `grounding`
(what the run retrieved against what the document cited) and the resolution
it made, rather than a reconcile ledger.

The loop assembles a `TraceBuilder` as it runs and emits a dict; the framework
layer appends it as one JSONL line. Keeping file IO out of the loop keeps the
core testable with plain data.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, NotRequired, TypedDict

from ..agentloop import RunTrace


class ReviewNote(TypedDict):
    """One reason the review refused a run's document."""

    check: Literal["exposure", "conformance"]
    where: str
    problem: str


class RunSummary(TypedDict):
    """What a run spent and gathered, persisted on its row. While the run is
    going, `activity` says what it is doing and `statements_cited` is 0."""

    activity: str | None
    turns: int
    duration_s: float
    tokens: dict[str, int]
    statements_retrieved: int
    statements_cited: int
    gaps_filed: int
    #: The statements the finished document cited, written or refused.
    cited_statement_ids: NotRequired[list[str]]
    #: Why the review refused the document, when it did.
    review_findings: NotRequired[list[ReviewNote]]
    #: Concept links of the saved document, as written, that matched no
    #: concept or more than one and so read as plain text.
    unmatched_concept_links: NotRequired[list[str]]


@dataclass
class TraceBuilder:
    run: RunTrace
    #: the documentation run this trace belongs to, when one is recorded.
    run_id: str | None = None
    #: the request the run was asked to document.
    prompt: str = ""
    #: what the request named, before the run resolved anything.
    requested_set: str | None = None
    requested_type: str | None = None
    #: what the run wrote against, and why it chose that.
    guideline_set: str | None = None
    document_type: str | None = None
    resolution_reason: str | None = None
    #: knowledge gaps filed during the run, each "gap_id :: text".
    reported_gaps: list[str] = field(default_factory=list)
    #: the gaps the emitted document declared for itself.
    declared_gaps: list[str] = field(default_factory=list)
    #: emits the harness sent back, each with why (no ids, unretrieved ids,
    #: blank body). The anti-invention gate's own record.
    refused_emits: list[str] = field(default_factory=list)
    #: One entry per independent review. The reviewer gate's own record.
    reviews: list[dict[str, object]] = field(default_factory=list)
    #: Concept links of the last submission that matched no single concept.
    unmatched_links: list[str] = field(default_factory=list)

    def progress(
        self,
        activity: str | None,
        *,
        elapsed_s: float,
        retrieved: int,
    ) -> RunSummary:
        return {
            "activity": activity,
            "turns": self.run.model_turns,
            "duration_s": round(elapsed_s, 1),
            "tokens": dict(self.run.tokens),
            "statements_retrieved": retrieved,
            "statements_cited": 0,
            "gaps_filed": len(self.reported_gaps),
        }

    def build(
        self,
        *,
        outcome: str,
        latency_ms: float,
        grounding: Mapping[str, int],
        cited: list[str],
    ) -> dict[str, object]:
        run = self.run
        return {
            "run_id": self.run_id,
            "prompt": self.prompt,
            "model": run.model,
            "provider": run.provider,
            "outcome": outcome,
            "requested_set": self.requested_set,
            "requested_type": self.requested_type,
            "guideline_set": self.guideline_set,
            "document_type": self.document_type,
            "resolution_reason": self.resolution_reason,
            "op_count": run.op_count,
            "op_cap": run.op_cap,
            "wall_clock_s_limit": run.wall_clock_s,
            "latency_ms": round(latency_ms, 2),
            "model_turns": run.model_turns,
            "phase_ms": run.phase_ms(),
            "tool_calls": [tc.as_dict() for tc in run.tool_calls],
            "grounding": grounding,
            "reported_gaps": self.reported_gaps,
            "declared_gaps": self.declared_gaps,
            "refused_emits": self.refused_emits,
            "reviews": self.reviews,
            "tokens": run.token_totals(),
            "turn_usage": run.turn_usage,
            "summary": self.progress(
                None,
                elapsed_s=latency_ms / 1000.0,
                retrieved=grounding["retrieved_ids"],
            )
            | {"statements_cited": len(cited), "cited_statement_ids": cited}
            | (
                {"unmatched_concept_links": self.unmatched_links}
                if self.unmatched_links and outcome == "document_written"
                else {}
            ),
            "forced_finalize": run.forced_finalize,
            "degraded": run.degraded,
            "notes": run.notes,
        }
