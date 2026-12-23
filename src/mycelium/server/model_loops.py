"""Tool entry points into the model loops: Ask, Ingest and Connect.

Each runs their loop inside the call, under the shared model-loop budget (see
`admission`). None writes the substrate directly: Ingest and Connect produce drafts.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError

from ..runtime import context, db
from .drafts import _auto_submit
from .publications import guides_for_answer
from .registry import tool

if TYPE_CHECKING:
    from ..ingest import IngestConfig
    from ..ingest.connect import Target
    from ..ingest.schema import IngestResult
    from ..model_settings import ModelSnapshot


class AskIsExternal(ToolError, ValueError):
    """Ask runs no model while it is set to External agent. A `ToolError`
    so MCP clients see the message, a `ValueError` so HTTP answers 400."""


ASK_EXTERNAL = (
    "Ask is set to External agent on this server, so it runs no model. "
    "Research the question yourself with the read tools (search_statements, "
    "get_statements, grep_statements, search_entities, get_entity) and answer "
    "with the statement ids you used, as the mycelium-research skill describes."
)


@tool(role="reader")
def ask(
    question: str,
    depth: Literal["standard", "quick"] = "standard",
    verbose: bool = False,
) -> dict[str, object]:
    """Resolve a natural-language question against the substrate, honestly.

    The higher-level entry point for callers who don't want to compose the read
    primitives by hand (docs generation, internal support). Under the hood it
    runs an in-process Sonnet reasoning loop that drives the same read
    primitives, follows typed links, re-searches for semantically-adjacent
    statements, and synthesises a structured answer that is explicit about gaps
    and provenance.

    By default returns only `outcome`, `answer`, and `confidence` for an
    answered question, or `outcome` and `question` when clarification is needed.
    Important limitations remain in the answer text. Re-ask with the clarified
    question to resolve ambiguity.

    An answer also has `published_documents` when live external guides cite
    its statements: up to three guides, each in every live language. Share the
    `url` in the reader's `locale`; check `audience` and `freshness` first.

    Set `verbose=True` for the full result: interpretation, gaps, provenance,
    and trace for answers; candidates, known_so_far, and trace for clarification.
    This affects response detail only, not retrieval or reasoning effort.

    `depth` trades thoroughness for latency:
      * `standard` (default) — the full loop: recon, targeted retrieval, and a
        concept-seeded adjacency re-search before concluding. Most thorough;
        can run tens of seconds.
      * `quick` — a latency-boxed fast path for callers with a hard timeout
        (e.g. an MCP client that drops the call at ~30s). Drops the adjacency
        floor and tightens the caps so it collapses to recon -> a targeted read
        or two -> answer, returning a real answer well inside the window. It can
        miss unlinked-but-relevant statements the adjacency re-search would find,
        so gaps/confidence are your guide.

    The call runs a multi-second reasoning loop bounded by an operation cap and
    a wall-clock budget; on exhaustion it degrades to a low-confidence partial
    answer rather than raising.

    While Ask is set to External agent the server runs no model: the tool is
    left out of `tools/list` and a call is refused with `ASK_EXTERNAL`.
    """
    from .. import model_settings
    from ..ask import AskConfig, run_ask
    from ..ask.config import for_depth

    selected = model_settings.require("ask")
    if selected.external_agent:
        raise AskIsExternal(ASK_EXTERNAL)
    config = for_depth(AskConfig.from_env(selected), depth)
    if config.trace_log_path is None:
        config = replace(
            config, trace_log_path=str(context().data_dir / "ask_trace.jsonl")
        )
    result = run_ask(question, config=config)
    if result.outcome == "needs_clarification":
        if verbose:
            return result.model_dump()
        return {"outcome": result.outcome, "question": result.question}
    fields = None if verbose else {"outcome", "answer", "confidence"}
    response = result.model_dump(include=fields)
    if guides := guides_for_answer(question, result.provenance):
        response["published_documents"] = guides
    return response


@tool(role="writer")
def ingest(text: str, system: str | None = None) -> dict[str, Any]:
    """Extract knowledge from free text and emit a reviewable DRAFT of proposed
    substrate changes. Never writes to the substrate live.

    The higher-level write-side counterpart to `ask`: hand it a block of text
    (release notes, a spec excerpt, support transcript) and it runs an
    in-process Sonnet loop that extracts atomic statements, reconciles each one
    against existing knowledge with the read primitives, classifies it
    (new/duplicate/refinement/contradiction), and proposes links — then queues
    the result as a DRAFT for review before anything is applied. The inner model is
    given only read tools plus one terminal emit tool; it has no write path. The
    draft is created in deterministic code, so nothing is ever written live.

    `system` (an entity id or exact name) is the app or platform the text
    is about when it is not the knowledge base's own product, such as a
    payment platform's setup guide; every statement the draft creates gets
    it. A `system` that names no entity fails the call.

    While internal draft review is on, the draft is submitted to the
    reviewer at once; otherwise it stays open for curation. Alias
    suggestions go to a separate draft, each awaiting a person's decision.

    Returns one of two shapes (discriminated by `outcome`):
      * `draft_created` — `draft_id` ("drf_…"), `alias_draft_id` (or null),
        `submitted_for_review`, the queued `ops`, `flagged` contradictions,
        `skipped_duplicates`, and `trace`.
      * `nothing_to_ingest` — a `reason` (all duplicates / nothing extractable /
        degraded) and `trace`.
      * `waiting_for_agent` — while ingest is set to External agent: the
        loop's work is queued for an outside agent as `agent_task`, and
        `get_agent_task` shows the draft it makes.

    The call runs a multi-second reasoning loop bounded by an operation cap and
    a wall-clock budget; on exhaustion it degrades to a forced emit (or
    `nothing_to_ingest`) rather than raising.
    """
    from .. import model_settings
    from ..ingest import external, run_ingest
    from . import systems

    system_id = systems.resolve(system)
    selected = model_settings.require("ingest")
    if selected.external_agent:
        return external.queue(
            "ingest", external.LoopState(text=text, system=system_id), _requester()
        )
    config = ingest_config(selected)
    result = run_ingest(text, config=config, system=system_id)
    response = result.model_dump()
    if result.outcome == "draft_created":
        response["submitted_for_review"] = _auto_submit(result.draft_id)
    return response


def ingest_config(selected: ModelSnapshot) -> IngestConfig:
    from ..ingest import IngestConfig

    config = IngestConfig.from_env(selected)
    if config.trace_log_path is None:
        config = replace(
            config, trace_log_path=str(context().data_dir / "ingest_trace.jsonl")
        )
    return config


@tool(role="writer")
def connect_statements(statement_ids: list[str]) -> dict[str, Any]:
    """Propose links and concept mentions for existing statements that have
    none, as a reviewable DRAFT. Never writes to the substrate live.

    Runs the ingest loop over the given statements instead of free text: it
    searches around each one and proposes `add_links` edges that touch a
    given statement, aliases a given statement uses for an existing concept,
    and new concepts a given statement names. It never creates, rewrites,
    merges or deletes a statement; any such proposal is dropped and flagged,
    and so is an edge that points the wrong way.

    The connect action's saved settings choose the model and bound the run:
    at most `batch_size` statements per call, an operation cap, a wall clock
    and a token cap. The draft goes to review exactly as an ingest draft
    does. Returns the same shapes as `ingest`, with `tokens` (every token the
    run's model calls used), and `gaps_filed`: the knowledge gaps opened
    for statements too badly phrased to connect. The statements it looked at
    are not offered to "connect next" again until they or the statements
    around them change. While connect is set to External agent the run is
    queued for an outside agent (`waiting_for_agent`, as for `ingest`).
    """
    from .. import knowledge_health, model_settings, product_settings
    from ..ingest import external
    from ..ingest.connect import config_from_settings, run_connect

    selected = model_settings.get("connect")
    if reason := model_settings.credentials_error("connect", selected):
        raise ValueError(reason)
    limits = product_settings.get(product_settings.ConnectSettings)
    ids = list(dict.fromkeys(statement_ids))
    if not ids:
        raise ValueError("statement_ids must name at least one statement")
    if len(ids) > limits.batch_size:
        raise ValueError(
            f"at most {limits.batch_size} statements per run; got {len(ids)}"
        )
    targets = knowledge_health.targets(db(), ids)
    if selected.external_agent:
        return external.queue(
            "connect", external.LoopState(statement_ids=ids), _requester()
        )
    config = replace(
        config_from_settings(selected, limits),
        trace_log_path=str(context().data_dir / "connect_trace.jsonl"),
    )
    result = run_connect(targets, known_name=_known_name, config=config)
    return connected(result, targets)


def _requester() -> str | None:
    from .. import auth

    principal = auth.current_principal.get()
    return None if principal is None else principal.id


def _known_name(name: str) -> bool:
    from .. import store

    return store.get_name_by_text(db(), name) is not None


def connected(result: IngestResult, targets: Sequence[Target]) -> dict[str, Any]:
    """Record what a connect run looked at, file rephrase gaps and submit its
    draft; the response the connect pass returns."""
    from .. import knowledge_health, store
    from ..ingest.connect import looked_at

    looked = looked_at(result.trace, targets)
    with store.transaction(db()):
        knowledge_health.record_attempts(
            db(), {item.statement_id: item.neighbours for item in looked}
        )
        gaps = [
            store.create_knowledge_gap(
                db(),
                knowledge_health.REPHRASE_GAP_PREFIX + item.rephrase,
                statement_id=item.statement_id,
            )
            for item in looked
            if item.rephrase is not None
            and not knowledge_health.has_open_gap(db(), item.statement_id)
        ]
    response = result.model_dump()
    used = result.trace.get("tokens")
    response["tokens"] = (
        sum(n for kind, n in used.items() if kind != "total")
        if isinstance(used, dict)
        else 0
    )
    response["gaps_filed"] = gaps
    if result.outcome == "draft_created":
        response["submitted_for_review"] = _auto_submit(result.draft_id)
    return response
