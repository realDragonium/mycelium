"""The eval-harness trace: one complete, machine-readable JSON record per run.

This is the input to scoring Mycelium vs. the markdown baseline, so it must be
complete — question, full outcome, every tool call + args + result size, op
count, model, latency, tokens, and the sub-question ledger.

The loop assembles a `TraceBuilder` as it runs and emits a dict; the framework
layer (server wiring) appends it as one JSONL line. Keeping file IO out of the
loop keeps the core testable with plain data.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue

from .. import ai_prompts
from ..agentloop import RunTrace


@dataclass
class TraceBuilder:
    question: str
    run: RunTrace
    prompts: list[ai_prompts.Reference] = field(default_factory=list)
    sub_question_ledger: list[dict[str, object]] = field(default_factory=list)
    adjacency_note: str | None = None
    evidence_checks: list[dict[str, JsonValue]] = field(default_factory=list)
    combined_reads: list[JsonValue] = field(default_factory=list)

    def build(
        self,
        *,
        outcome: str,
        latency_ms: float,
        floor: Mapping[str, object],
    ) -> dict[str, object]:
        run = self.run
        # Where the wall-clock went, persisted (not just in the flamegraph): the
        # collapsed per-phase totals, plus each model turn's own latency so an
        # outlier call is visible. Inference latency dominates this loop, so this
        # is the signal that matters most.
        model_turn_ms = [
            round(d, 1) for d in run.spans.per_span_ms().get("model_turn", [])
        ]
        return {
            "version": 2,
            "question": self.question,
            "model": run.model,
            "provider": run.provider,
            "prompts": [prompt.model_dump(mode="json") for prompt in self.prompts],
            "outcome": outcome,
            "op_count": run.op_count,
            "op_cap": run.op_cap,
            "wall_clock_s_limit": run.wall_clock_s,
            "latency_ms": round(latency_ms, 2),
            "model_turns": run.model_turns,
            "phase_ms": run.phase_ms(),
            "model_turn_ms": model_turn_ms,
            "tool_calls": [tc.as_dict() for tc in run.tool_calls],
            "sub_question_ledger": self.sub_question_ledger,
            "adjacency_note": self.adjacency_note,
            "floor": floor,
            "evidence_checks": self.evidence_checks,
            "combined_reads": self.combined_reads,
            "tokens": run.token_totals(),
            "turn_usage": run.turn_usage,
            "forced_finalize": run.forced_finalize,
            "degraded": run.degraded,
            "notes": run.notes,
        }
