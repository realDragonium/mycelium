"""The ingest trace: one complete, machine-readable JSON record per run.

The same discipline as `ask/trace.py` applies — record every tool call, op
count, model/latency/tokens — but the ledger
here is the *per-candidate reconcile ledger* plus the proposed ops, flagged
contradictions, and skipped duplicates, because the thing being scored is
"did each extracted fact get reconciled and classified before any op was
queued", not "was a question answered".

The loop assembles a `TraceBuilder` as it runs and emits a dict; the framework
layer (server wiring) appends it as one JSONL line. Keeping file IO out of the
loop keeps the core testable with plain data.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ..agentloop import RunTrace


@dataclass
class TraceBuilder:
    run: RunTrace
    #: length of the input text actually processed (after any truncation).
    input_chars: int = 0
    #: the per-candidate reconcile ledger (list of dicts from CandidateLedger).
    candidate_ledger: list[dict[str, object]] = field(default_factory=list)
    #: the ops queued into the draft (list of dicts from ProposedOp).
    proposed_ops: list[dict[str, object]] = field(default_factory=list)
    #: contradictions + hard-validation failures, with reasons.
    flagged: list[str] = field(default_factory=list)
    #: candidates skipped as duplicates ("candidate :: existing_id").
    skipped_duplicates: list[str] = field(default_factory=list)
    #: candidates left unprocessed when a budget cap fired mid-reconcile.
    gaps: list[str] = field(default_factory=list)

    def build(
        self,
        *,
        outcome: str,
        latency_ms: float,
        floor: Mapping[str, object],
    ) -> dict[str, object]:
        run = self.run
        return {
            "model": run.model,
            "provider": run.provider,
            "outcome": outcome,
            "input_chars": self.input_chars,
            "op_count": run.op_count,
            "op_cap": run.op_cap,
            "wall_clock_s_limit": run.wall_clock_s,
            "latency_ms": round(latency_ms, 2),
            "model_turns": run.model_turns,
            "tool_calls": [tc.as_dict() for tc in run.tool_calls],
            "candidate_ledger": self.candidate_ledger,
            "proposed_ops": self.proposed_ops,
            "flagged": self.flagged,
            "skipped_duplicates": self.skipped_duplicates,
            "gaps": self.gaps,
            "floor": floor,
            "tokens": run.token_totals(),
            "forced_finalize": run.forced_finalize,
            "degraded": run.degraded,
            "notes": run.notes,
        }
