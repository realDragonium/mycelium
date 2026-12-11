"""Shared harness primitives for the agent-loop packages.

`ask`, `ingest`, and `docgen` each drive one model context over the substrate
read tools inside a deterministic harness (recon/vocab fetch, the tool-use loop,
an anti-premature-closure floor, op-cap / wall-clock / max-turn ceilings, and
graceful degradation). The *shape* of each loop differs — ask has parallel tool
use and two terminals, ingest has one emit terminal and draft assembly — but a
spine of small, boundary-facing helpers is identical across them. That spine
lives here so the packages compose over it instead of each carrying a copy.

The loops import these helpers without reverse dependencies. Model requests
go through `mycelium.ai`; `model_turn` builds the request config the loops share.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict

import httpx

from . import ai
from .product_settings import LoopLimits
from .tracing import SpanRecorder

if TYPE_CHECKING:
    from .ask.substrate import SubstrateReader, ToolSpec

_TRACE_WRITE_LOCK = threading.Lock()

#: Cap on a serialized tool_result fed back to the model.
_TOOL_RESULT_MAX_CHARS = 20000

# --------------------------------------------------------------------------- #
# Budget gate
# --------------------------------------------------------------------------- #


def check_budget(
    trace: RunTrace, limits: LoopLimits, start: float, max_turns: int
) -> str | None:
    """The shared budget gate: op-cap, then wall-clock, then max-turns.

    Returns the forced-finalize reason string (`"op_cap"` / `"wall_clock"` /
    `"turn_limit"`) when a ceiling is hit, else None. Order matters — op_cap is
    checked before the (cheaper-to-exceed) wall clock, matching every call site.
    """
    if trace.op_count >= limits.op_cap:
        return "op_cap"
    if (time.monotonic() - start) > limits.wall_clock_s:
        return "wall_clock"
    if trace.model_turns >= max_turns:
        return "turn_limit"
    return None


# --------------------------------------------------------------------------- #
# Model call
# --------------------------------------------------------------------------- #


class LoopConfig(Protocol):
    """What a loop's config must carry to make a model request."""

    @property
    def model(self) -> str: ...
    @property
    def provider(self) -> ai.Provider: ...
    @property
    def reasoning_effort(self) -> ai.ReasoningEffort | None: ...
    @property
    def limits(self) -> LoopLimits: ...


def model_turn(
    task: ai.ToolTask,
    config: LoopConfig,
    *,
    client: ai.ClaudeClient | httpx.Client | None,
    cache: bool,
    request_timeout_s: float | None = None,
) -> ai.ModelResponse:
    """One model turn under the loop's saved model and request limits.

    `request_timeout_s` replaces the saved per-request timeout, for a loop
    that has less time left than that.
    """
    limits = config.limits
    return ai.turn(
        task,
        ai.ModelConfig(
            provider=config.provider,
            model=config.model,
            max_tokens=limits.max_tokens,
            request_timeout_s=(
                limits.request_timeout_s
                if request_timeout_s is None
                else request_timeout_s
            ),
            max_retries=limits.max_retries,
            thinking=limits.thinking,
            reasoning_effort=config.reasoning_effort,
            cache=cache,
        ),
        client=client,
    )


# --------------------------------------------------------------------------- #
# Response + message helpers
# --------------------------------------------------------------------------- #


def tool_uses(resp: ai.ModelResponse) -> list[ai.ToolUse]:
    return [block for block in resp.content if isinstance(block, ai.ToolUse)]


def first_tool_use(resp: ai.ModelResponse) -> ai.ToolUse | None:
    return next(iter(tool_uses(resp)), None)


def serialize(result: object) -> str:
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        text = str(result)
    if len(text) > _TOOL_RESULT_MAX_CHARS:
        kept = text[:_TOOL_RESULT_MAX_CHARS]
        # A cut inside an id can leave a shorter id that was never in the
        # result, and downstream provenance checks read this text. Losing a
        # few characters from an already-broken JSON fragment costs nothing.
        kept = re.sub(r"stm_\w*\Z", "", kept)
        text = kept + "\n…[truncated]"
    return text


def substrate_has(substrate: SubstrateReader, name: str) -> bool:
    has = getattr(substrate, "has", None)
    if callable(has):
        return bool(has(name))
    return any(spec.name == name for spec in substrate.tool_specs())


def collect_statement_ids(obj: object, acc: set[str]) -> None:
    """Recursively gather statement ids (`stm_…`) out of a tool result.

    What a loop has actually seen, from arbitrarily-shaped read results.
    `ask` uses it for fallback provenance when a run degrades; `docgen` uses
    it to check that a document only cites statements the run retrieved.
    Only an `id` key counts — a link's `to_id` is a pointer to something the
    run has NOT read, and treating it as seen would defeat both uses.
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "id" and isinstance(value, str) and value.startswith("stm_"):
                acc.add(value)
            else:
                collect_statement_ids(value, acc)
    elif isinstance(obj, list):
        for item in obj:
            collect_statement_ids(item, acc)


def ids_present_in(text: str, ids: Iterable[str]) -> set[str]:
    """Which of `ids` appear in `text` as whole ids."""
    return {i for i in ids if re.search(r"(?<!\w)" + re.escape(i) + r"(?!\w)", text)}


def append_tool_result(
    messages: list[dict[str, object]], tool_use_id: str, content: str, *, is_error: bool
) -> None:
    """Answer one tool_use with already-serialized text, keeping all results
    for one assistant turn in its following user message."""
    block = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": content,
        "is_error": is_error,
    }
    pending = messages[-1] if messages else {}
    answers = pending.get("content")
    if (
        pending.get("role") == "user"
        and isinstance(answers, list)
        and any(
            isinstance(item, dict) and item.get("type") == "tool_result"
            for item in answers
        )
    ):
        answers.append(block)
    else:
        messages.append({"role": "user", "content": [block]})


def append_tool_error(
    messages: list[dict[str, object]], tool_use_id: str, message: str
) -> None:
    append_tool_result(messages, tool_use_id, message, is_error=True)


# --------------------------------------------------------------------------- #
# Tool wiring
# --------------------------------------------------------------------------- #


def read_tool_defs(specs: list[ToolSpec]) -> list[dict[str, object]]:
    """The read primitives, as tool defs for the model — the shared head of each
    package's `build_tools` (terminal tools are appended per package)."""
    return [
        {"name": s.name, "description": s.description, "input_schema": s.input_schema}
        for s in specs
    ]


# --------------------------------------------------------------------------- #
# Trace: what every loop records about a run. Each package's `TraceBuilder`
# holds one `RunTrace` beside its own ledger and owns its `build()` record shape.
# --------------------------------------------------------------------------- #


@dataclass
class ToolCallRecord:
    name: str
    arguments: dict[str, object]
    result_size: int
    ok: bool
    counts_as_op: bool
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "arguments": self.arguments,
            "result_size": self.result_size,
            "ok": self.ok,
            "counts_as_op": self.counts_as_op,
            "error": self.error,
        }


def _result_size(result: object) -> int:
    """Cheap, robust size signal for a tool result (count of items, else chars)."""
    if result is None:
        return 0
    if isinstance(result, list):
        return len(result)
    if isinstance(result, dict):
        for key in ("statements", "entities", "results"):
            v = result.get(key)
            if isinstance(v, list):
                return len(v)
        return len(result)
    try:
        return len(str(result))
    except Exception:  # noqa: BLE001
        return 0


class TurnUsage(TypedDict):
    phase: NotRequired[str]
    input: int
    cache_read: int
    cache_creation: int
    output: int


@dataclass
class RunTrace:
    model: str
    op_cap: int
    wall_clock_s: float
    provider: ai.Provider = "claude"
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    op_count: int = 0
    model_turns: int = 0
    tokens: dict[str, int] = field(
        default_factory=lambda: {
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_creation": 0,
        }
    )
    #: Token usage per completed model turn, in order, so usage can be
    #: attributed to the turn that spent it.
    turn_usage: list[TurnUsage] = field(default_factory=list)
    forced_finalize: str | None = None
    degraded: bool = False
    notes: list[str] = field(default_factory=list)
    #: Per-phase timing (opening reads / model turns / tool calls), exported
    #: as a speedscope flamegraph.
    spans: SpanRecorder = field(default_factory=SpanRecorder)

    @classmethod
    def for_config(cls, config: LoopConfig) -> RunTrace:
        return cls(
            model=config.model,
            provider=config.provider,
            op_cap=config.limits.op_cap,
            wall_clock_s=config.limits.wall_clock_s,
        )

    def span(self, name: str) -> AbstractContextManager[None]:
        return self.spans.span(name)

    def record_tool_call(
        self,
        name: str,
        arguments: Mapping[str, object],
        result: object,
        *,
        ok: bool,
        counts_as_op: bool,
        error: str | None = None,
    ) -> None:
        if counts_as_op:
            self.op_count += 1
        self.tool_calls.append(
            ToolCallRecord(
                name=name,
                arguments=dict(arguments),
                result_size=_result_size(result),
                ok=ok,
                counts_as_op=counts_as_op,
                error=error,
            )
        )

    def add_usage(self, usage: ai.Usage) -> None:
        """Count tokens a turn spent without completing."""
        self.tokens["input"] += usage.input_tokens
        self.tokens["output"] += usage.output_tokens
        self.tokens["cache_read"] += usage.cache_read_input_tokens
        self.tokens["cache_creation"] += usage.cache_creation_input_tokens

    def add_turn(self, usage: ai.Usage, *, phase: str | None = None) -> None:
        """Count one completed model turn and what it spent."""
        self.model_turns += 1
        self.add_usage(usage)
        spent: TurnUsage = {
            "input": usage.input_tokens,
            "cache_read": usage.cache_read_input_tokens,
            "cache_creation": usage.cache_creation_input_tokens,
            "output": usage.output_tokens,
        }
        self.turn_usage.append({"phase": phase, **spent} if phase else spent)

    def token_totals(self) -> dict[str, int]:
        return self.tokens | {"total": self.tokens["input"] + self.tokens["output"]}

    def phase_ms(self) -> dict[str, float]:
        """Where the wall clock went: total time per span name."""
        return {
            name: round(sum(spans), 1)
            for name, spans in self.spans.per_span_ms().items()
        }


def write_record(path: str | Path, record: Mapping[str, object]) -> None:
    """Append a JSONL record, rotating at 10 MB with one older generation.

    MYCELIUM_TRACE_LOG_MAX_BYTES overrides the limit; 0 disables rotation.
    Best-effort: a logging failure must never mask the result.
    """
    try:
        try:
            limit = int(os.environ.get("MYCELIUM_TRACE_LOG_MAX_BYTES", "10000000"))
        except ValueError:
            limit = 10_000_000
        if limit < 0:
            limit = 10_000_000
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode(
            "utf-8"
        )
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with _TRACE_WRITE_LOCK:
            if limit and p.exists():
                size = p.stat().st_size
                if size and size + len(line) > limit:
                    p.replace(p.with_name(p.name + ".1"))
            with p.open("ab") as fh:
                fh.write(line)
    except Exception:  # noqa: BLE001
        pass
