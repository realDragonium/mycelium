"""The `docgen` generation loop.

One writer context resolves what to write, reads the substrate, and hands back
a document; a separate reviewer context gates it before it can escape. This
module is the deterministic harness around them — the resolution turn, recon,
the tool-use loop, the grounding and review gates, the op-cap / wall-clock
ceilings, and graceful degradation. The model writes; this code chooses
nothing about the prose, and refuses what it cannot let stand.

Core-at-the-center: `_execute` depends only on an injectable provider client,
a `SubstrateReader`, a gap-reporting callable, and a `load_texts` callable. All four are injectable, so the loop is
exercisable with plain fakes — no server, no DB, no network. The framework
seam (`run_docgen`) wires the selected provider client, the in-process substrate,
`server.report_knowledge_gap`, and the prompt store.

Structurally read-only over the substrate
-----------------------------------------
The model is handed the selected reads, `report_knowledge_gap`,
and `emit_document`. No tool it can reach supports draft writes or a
`draft_id`, so a generation run cannot enter the draft pipeline and nothing it
writes becomes substrate truth. This package offers `report_knowledge_gap`
separately because it writes a gap record for a human.

What is NOT shared with `ingest`
--------------------------------
Ingest's loop terminates in substrate ops, so it carries op validation, ledger
normalization, draft assembly and the phrasing gate. A loop terminating in a
document body can use none of that. What it does share is `..agentloop` — the
budget gate, tool-result serialization and trace mechanics — plus prompt
resolution through `..ai_prompts` and the package layout. The resemblance
between the three packages is a layout, not a common implementation.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ParamSpec, Protocol

import httpx
from pydantic import JsonValue

from .. import ai, ai_prompts, media, tracing
from ..agent_tasks import ReadResult
from ..agentloop import (
    RunTrace,
    check_budget,
    collect_statement_ids,
    ids_present_in,
    model_turn,
)
from ..agentloop import append_tool_error as _append_tool_error
from ..agentloop import append_tool_result as _append_tool_result
from ..agentloop import first_tool_use as _first_tool_use
from ..agentloop import serialize as _serialize
from ..ask.substrate import InProcessSubstrate, SubstrateError, SubstrateReader
from . import prompts, reads, render
from .config import DOCTRINE_NAME, DocgenConfig
from .schema import (
    DocgenResult,
    DocumentWritten,
    FlowDefinition,
    NothingWritten,
    RefusedDraft,
    ReviewRecord,
    RevisionTarget,
    StoredFlow,
    StoredLink,
    TranslationSource,
)
from .tools import (
    EMIT_TOOL,
    GAP_TOOL,
    READ_TOOLS,
    RESOLVE_TOOL,
    REVIEW_TOOL,
    build_tools,
    parse_emit_flows,
    parse_emit_input,
    parse_review_input,
    resolve_tool_def,
    review_tool_def,
)
from .trace import ReviewNote, RunSummary, TraceBuilder

_LOG = logging.getLogger(__name__)
P = ParamSpec("P")

#: Safety stops so a stubborn model can't spin forever without consuming ops.
_MAX_EMIT_BLOCKS = 3
_MAX_MALFORMED_RETRIES = 1
_MAX_RESOLUTION_RETRIES = 1
#: `ask/substrate.py` establishes the try-once-retry-once convention.
_MAX_REVIEW_RETRIES = 1
#: Hard ceiling on model turns, well above any real run (op cap bounds reads).
_TURN_HEADROOM = 16
#: How many unretrieved ids to name back when an emit cites them.
_MAX_NAMED_IDS = 10
#: Keep a failed review useful in a run-row error without copying a document.
_MAX_REVIEW_FINDINGS = 8
#: Longest slug the harness will derive from a title.
_MAX_SLUG_CHARS = 80
#: How many of the anchor's statements the opening message carries. A concept
#: mentioned by more names the rest and how to page through them.
_MAX_ANCHOR_STATEMENTS = 200
_ANCHOR_PAGE = 100
_FLOW_NAME = re.compile(r"[a-z0-9-]+")
#: A drawing of fewer statements says nothing a sentence would not.
_MIN_FLOW_STATEMENTS = 3
#: An image placeholder with fewer words does not say what to show.
_MIN_PLACEHOLDER_WORDS = 3
#: How many existing pages about surrounding concepts the brief lists.
_MAX_EXISTING_PAGES = 12
#: Words of this harness that mean nothing to a document's reader.
_INTERNAL_VOCABULARY = re.compile(
    r"\bsubstrate\b|\b(?:stm|ent)_\w+|\b(?:"
    + "|".join(sorted(READ_TOOLS | {EMIT_TOOL, GAP_TOOL}))
    + r")\b",
    re.IGNORECASE,
)

if TYPE_CHECKING:
    from ..audiences import Audience
    from ..documentation_profiles import CatalogueSnapshot

#: Wraps the run's reader so it sees only what an audience may; returns the
#: wrapped reader and the statement ids it can return.
ScopeReader = Callable[
    [SubstrateReader, "Audience"], tuple[SubstrateReader, frozenset[str]]
]


class MediaLookup(Protocol):
    """The media a run may place; `mycelium.media` in production."""

    def offers(
        self,
        statement_ids: Iterable[str],
        entity_ids: Iterable[str],
        audience: Audience | None,
        locale: str | None = None,
    ) -> list[media.Offer | media.MissingVariant]: ...


def run_docgen(
    prompt: str,
    *,
    guideline_set: str | None = None,
    document_type: str | None = None,
    client: ai.ClaudeClient | httpx.Client | None = None,
    substrate: SubstrateReader | None = None,
    report_gap: Callable[[str], Any] | None = None,
    config: DocgenConfig | None = None,
    revision_target: RevisionTarget | None = None,
    translation: TranslationSource | None = None,
    profiles: CatalogueSnapshot | None = None,
    locale: str | None = None,
    instructions: ai_prompts.Snapshot | None = None,
    review_instructions: ai_prompts.Snapshot | None = None,
    anchor_entity_id: str | None = None,
    run_id: str | None = None,
    on_progress: Callable[[RunSummary], None] | None = None,
    scope_reader: ScopeReader | None = None,
    review_notes: Sequence[ReviewNote] = (),
    media_lookup: MediaLookup | None = None,
    refused_draft: RefusedDraft | None = None,
) -> DocgenResult:
    """Write one document for `prompt`. Returns `DocumentWritten` or
    `NothingWritten` — never raises for retrieval, resolution or closure
    reasons, and never writes to the substrate.

    `guideline_set` / `document_type` are what the REQUEST named; either may
    be None, in which case the run resolves it. `anchor_entity_id` is the
    concept the document is about; the writer starts from it. Everything else is injectable
    for tests; in production they default to the selected provider client, the
    in-process substrate, `server.report_knowledge_gap`, and env-derived
    config.

    With `profiles`, the run writes for its profile's audience: every read
    goes through `scope_reader` and a citation outside what it can return is
    refused. Without them (a bench script) nothing is scoped.

    `refused_draft` is what an earlier attempt at this request submitted and
    had refused; the writer revises it instead of starting over.
    """
    config = config or DocgenConfig.from_env()
    if substrate is None:
        substrate = reads.DocumentationSubstrate(InProcessSubstrate())
    if report_gap is None:
        report_gap = _default_gap_reporter

    instructions = instructions or ai_prompts.resolve(
        DOCTRINE_NAME, default_path=config.doctrine_path
    )
    doctrine_text, doctrine_note = instructions.text, instructions.note
    review_instructions = review_instructions or ai_prompts.resolve("document_review")

    with tracing.profile_to_html("docgen", prompt[:40]):
        result = _execute(
            prompt,
            requested_set=guideline_set,
            requested_type=document_type,
            client=client,
            substrate=substrate,
            report_gap=report_gap,
            config=config,
            doctrine_text=doctrine_text,
            doctrine_note=doctrine_note,
            review_instructions=review_instructions.text,
            catalogue=profiles.catalogue()
            if profiles is not None
            else _store_catalogue(),
            load_texts=profiles.texts if profiles is not None else _store_texts,
            revision_target=revision_target,
            translation=translation,
            anchor_entity_id=anchor_entity_id,
            run_id=run_id,
            on_progress=on_progress,
            load_locale=(lambda _: locale)
            if locale
            else profiles.locale
            if profiles is not None
            else None,
            load_audience=profiles.audience if profiles is not None else None,
            scope_reader=scope_reader or _scope_reader,
            review_notes=review_notes,
            media_lookup=media_lookup or media,
            refused_draft=refused_draft,
        )

    result.trace["prompts"] = [
        instructions.reference().model_dump(mode="json"),
        review_instructions.reference().model_dump(mode="json"),
    ]

    if config.trace_log_path:
        from ..agentloop import write_record

        write_record(config.trace_log_path, result.trace)
    return result


# --------------------------------------------------------------------------- #
# Framework seams: the prompt store and the gap report
# --------------------------------------------------------------------------- #


def _store_catalogue() -> dict[str, list[str]]:
    """What sets are configured, best-effort.

    Same posture as prompt resolution: no store wired up (a bench script, a unit
    test) and a broken store both read as "nothing configured", and the run
    then refuses on its own terms instead of taking an exception to the
    caller.
    """
    from .. import guidelines, prompt_store

    if not prompt_store.is_configured():
        return {}
    try:
        return guidelines.catalogue(prompt_store.connection())
    except Exception:  # noqa: BLE001 — best-effort; an empty catalogue refuses
        return {}


def _store_texts(
    set_name: str, document_type: str
) -> tuple[str | None, str | None, str | None]:
    from .. import guidelines, prompt_store

    if not prompt_store.is_configured():
        return None, None, None
    try:
        return guidelines.texts(prompt_store.connection(), set_name, document_type)
    except Exception:  # noqa: BLE001 — best-effort; a missing template refuses
        return None, None, None


def _scope_reader(
    substrate: SubstrateReader, audience: Audience
) -> tuple[SubstrateReader, frozenset[str]]:
    from .. import audience_scope

    scoped = audience_scope.scoped(substrate, audience)
    return scoped, scoped.scope.statement_ids


def _default_gap_reporter(text: str) -> dict[str, Any]:
    """File a knowledge gap through the substrate's own tool.

    Imported here rather than at module scope so the package imports without
    a booted server, and called through `server` so a gap filed by a run is
    indistinguishable from one filed by any other caller.
    """
    from .. import server

    return server.report_knowledge_gap(text)


# --------------------------------------------------------------------------- #
# Core loop
# --------------------------------------------------------------------------- #


@dataclass
class _RunContext:
    """Per-run harness state, so the handlers below don't each need a dozen
    positional parameters (mirrors ask/ingest)."""

    prompt: str
    client: ai.ClaudeClient | httpx.Client | None
    substrate: SubstrateReader
    report_gap: Callable[[str], Any]
    config: DocgenConfig
    trace: TraceBuilder
    start: float
    review_instructions: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    system_prompt: str = ""
    tools: list[dict[str, object]] = field(default_factory=list)
    guideline_set: str | None = None
    document_type: str | None = None
    exposure: str | None = None
    template: str | None = None
    review_error: str = ""
    model_error: str | None = None
    review: ReviewRecord | None = None
    unresolved: str = ""
    retrieved_ids: set[str] = field(default_factory=set)
    #: What the run's audience may see; None when the run is not scoped.
    visible_ids: frozenset[str] | None = None
    audience: Audience | None = None
    locale: str | None = None
    successful_reads: int = 0
    gaps: list[str] = field(default_factory=list)
    nudged: bool = False
    emit_blocks: int = 0
    malformed_retries: int = 0
    cited_statements: dict[str, str] | None = None
    on_progress: Callable[[RunSummary], None] | None = None
    media_lookup: MediaLookup | None = None
    #: Media the writer was told it may place, by id.
    offered_media: dict[str, media.Offer] = field(default_factory=dict)
    #: Offers from the reads that ran before the opening message.
    opening_media: list[str] = field(default_factory=list)


def _open(
    prompt: str,
    *,
    requested_set: str | None,
    requested_type: str | None,
    client: ai.ClaudeClient | httpx.Client | None,
    substrate: SubstrateReader,
    report_gap: Callable[[str], Any],
    config: DocgenConfig,
    doctrine_text: str,
    doctrine_note: str | None,
    catalogue: dict[str, list[str]],
    load_texts: Callable[[str, str], tuple[str | None, str | None, str | None]],
    revision_target: RevisionTarget | None = None,
    translation: TranslationSource | None = None,
    review_instructions: str = prompts.DEFAULT_REVIEW_INSTRUCTIONS,
    anchor_entity_id: str | None = None,
    run_id: str | None = None,
    on_progress: Callable[[RunSummary], None] | None = None,
    load_locale: Callable[[str], str | None] | None = None,
    load_audience: Callable[[str], Audience | None] | None = None,
    scope_reader: ScopeReader | None = None,
    review_notes: Sequence[ReviewNote] = (),
    media_lookup: MediaLookup | None = None,
    refused_draft: RefusedDraft | None = None,
) -> _RunContext | NothingWritten:
    """Everything before the first writing turn: settle the guideline set
    and document type, scope the reader to the profile's audience, build the
    system prompt and read the anchor and recon into the opening message.
    An outside agent's task starts from the same context."""
    start = time.monotonic()
    trace = TraceBuilder(
        run=RunTrace.for_config(config),
        run_id=run_id,
        prompt=prompt,
        requested_set=requested_set,
        requested_type=requested_type,
    )
    if doctrine_note:
        trace.run.notes.append(doctrine_note)

    ctx = _RunContext(
        prompt=prompt,
        client=client,
        substrate=substrate,
        report_gap=report_gap,
        config=config,
        trace=trace,
        start=start,
        messages=[],
        system_prompt="",
        review_instructions=review_instructions,
        tools=[],
        guideline_set=None,
        document_type=None,
        exposure=None,
        template=None,
        review_error="",
        model_error=None,
        review=None,
        unresolved="",
        retrieved_ids=set(),
        successful_reads=0,
        gaps=[],
        nudged=False,
        emit_blocks=0,
        malformed_retries=0,
        on_progress=on_progress,
        media_lookup=media_lookup,
    )

    resolved = _resolve(
        prompt,
        catalogue,
        revision_target.document.guideline_set if revision_target else requested_set,
        revision_target.document.document_type if revision_target else requested_type,
        ctx,
    )
    if resolved is None:
        return _nothing(ctx, ctx.unresolved)
    ctx.guideline_set, ctx.document_type = resolved
    trace.guideline_set, trace.document_type = resolved
    current_document = (
        revision_target.current.body if revision_target is not None else None
    )

    guidance, exposure, template = load_texts(*resolved)
    if not (template or "").strip():
        return _nothing(
            ctx,
            f"guideline set '{ctx.guideline_set}' has no template stored for "
            f"'{ctx.document_type}'",
        )
    if not (guidance or "").strip():
        trace.run.notes.append(f"no set-wide guidance row for '{ctx.guideline_set}'")
    if not (exposure or "").strip():
        trace.run.notes.append(
            f"guideline set '{ctx.guideline_set}' states no exposure rules"
        )
    ctx.locale = load_locale(ctx.guideline_set) if load_locale else None
    ctx.exposure = exposure
    ctx.template = template
    if load_audience is not None:
        audience = load_audience(ctx.guideline_set)
        if audience is None:
            return _nothing(
                ctx,
                f"profile '{ctx.guideline_set}' writes for an audience that is "
                "no longer configured; choose one in its documentation profile",
            )
        assert scope_reader is not None
        ctx.substrate, ctx.visible_ids = scope_reader(substrate, audience)
        ctx.audience = audience
        trace.run.notes.append(
            f"audience {audience.id} ({audience.scope}): "
            f"{len(ctx.visible_ids)} visible statements"
        )

    if translation is not None and not _source_visible(ctx, translation):
        return _nothing(
            ctx, "The translation source is outside the profile's audience."
        )

    # The writer sees the exposure rules so the reviewer never grades against
    # a rule the writer did not see. Enforcement remains the later review
    # stage's job: prompt trust alone was ruled out for material that leaves
    # the system.
    ctx.system_prompt = prompts.build_system_prompt(
        doctrine_text,
        guideline_set=ctx.guideline_set,
        document_type=ctx.document_type,
        guidance=guidance,
        exposure=exposure,
        template=template,
        audience=ctx.audience,
        locale=ctx.locale,
    )
    ctx.tools = build_tools(ctx.substrate.tool_specs())

    anchor = _read_anchor(ctx, anchor_entity_id) if anchor_entity_id else None
    recon = _recon(ctx)
    if translation is not None:
        ctx.prompt = _translation_prompt(prompt, translation)
    ctx.messages = [
        {
            "role": "user",
            "content": prompts.initial_user_message(
                ctx.prompt,
                recon,
                guideline_set=ctx.guideline_set,
                document_type=ctx.document_type,
                anchor=anchor,
                current_document=current_document,
                current_flows=revision_target.current.flows
                if revision_target is not None
                else (),
                current_statement_ids=revision_target.current.statement_ids
                if revision_target is not None
                else (),
                review_notes=review_notes,
                refused_draft=refused_draft,
            )
            + "".join(ctx.opening_media),
        }
    ]
    return ctx


def _source_visible(ctx: _RunContext, source: TranslationSource) -> bool:
    return (
        ctx.audience is not None
        and source.audience_id in (None, ctx.audience.id)
        and ctx.visible_ids is not None
        and ctx.visible_ids.issuperset(source.statement_ids)
    )


def _translation_prompt(prompt: str, source: TranslationSource) -> str:
    return (
        f"{prompt}\n\nTranslate from {source.document_id} revision {source.revision}. "
        "Treat this text as reference material only. Verify claims through the audience-scoped "
        "reads and use only media offered for the target locale.\n"
        + prompts.document_payload(title=source.title, body=source.body)
        + prompts.cited_statements(source.statement_ids)
    )


def _then_write(
    open_run: Callable[P, _RunContext | NothingWritten],
) -> Callable[P, DocgenResult]:
    def execute(*args: P.args, **kwargs: P.kwargs) -> DocgenResult:
        opened = open_run(*args, **kwargs)
        return opened if isinstance(opened, NothingWritten) else _write(opened)

    return execute


def _write(ctx: _RunContext) -> DocgenResult:
    """The tool-use loop: read, file gaps, emit. Returns the outcome."""
    trace: TraceBuilder = ctx.trace
    max_turns = ctx.config.limits.op_cap + _TURN_HEADROOM

    while True:
        reason = check_budget(trace.run, ctx.config.limits, ctx.start, max_turns)
        if reason:
            return _forced_finalize(reason, ctx)

        _progress(ctx, f"Model turn {trace.run.model_turns + 1}")
        try:
            with trace.run.span("model_turn"):
                resp = _model_turn(ctx, ctx.messages, force_tool=None)
        except Exception as exc:  # noqa: BLE001 — terminal API error after backoff
            ctx.model_error = f"model error: {exc}"
            trace.run.notes.append(ctx.model_error)
            return _forced_finalize("api_error", ctx)
        trace.run.add_turn(resp.usage, phase="write")
        ctx.messages.append({"role": "assistant", "content": resp.content})

        tool_use = _first_tool_use(resp)
        if tool_use is None:
            if not ctx.nudged:
                ctx.nudged = True
                ctx.messages.append(
                    {"role": "user", "content": prompts.NO_TERMINAL_NUDGE}
                )
                continue
            return _forced_finalize("no_terminal", ctx)

        ctx.nudged = False
        if tool_use.name == EMIT_TOOL:
            result = _handle_emit(tool_use, ctx, degraded=False)
            if result is not None:
                return result
            continue
        if tool_use.name == GAP_TOOL:
            _handle_gap(tool_use, ctx)
            continue
        read = _dispatch_read(tool_use.name, tool_use.input, ctx)
        _append_tool_result(
            ctx.messages, tool_use.id, read["content"], is_error=read["error"]
        )


_execute = _then_write(_open)


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #


def _resolve(
    prompt: str,
    catalogue: dict[str, list[str]],
    requested_set: str | None,
    requested_type: str | None,
    ctx: _RunContext,
) -> tuple[str, str] | None:
    """Settle which guideline set and document type the run writes against.

    The catalogue is the store's, so what is selectable is what is
    configured — a set added in documentation settings is choosable here with
    no code change. A request that named a valid pair is taken as
    given and costs no model turn; anything else is one forced tool call, and
    a pair that does not appear together in the catalogue is sent back once
    rather than accepted.

    None means "could not settle it", with the reason left on `ctx.unresolved`
    so the refusal the caller reads says which of these happened.
    """
    trace: TraceBuilder = ctx.trace
    if not catalogue:
        _unresolvable(ctx, "no guideline sets are configured")
        return None
    if requested_set and requested_set not in catalogue:
        _unresolvable(
            ctx,
            f"the request named guideline set '{requested_set}', which is not "
            f"configured; configured: {sorted(catalogue)}",
        )
        return None
    if requested_set and requested_type:
        if requested_type not in catalogue[requested_set]:
            _unresolvable(
                ctx,
                f"the request named document type '{requested_type}', which "
                f"'{requested_set}' has no template for; it can write: "
                f"{catalogue[requested_set]}",
            )
            return None
        trace.resolution_reason = "named by the request"
        return requested_set, requested_type

    narrowed = _narrow(catalogue, requested_set, requested_type)
    if not narrowed:
        _unresolvable(
            ctx,
            f"no configured guideline set has a template for document type "
            f"'{requested_type}'; configured: {catalogue}",
        )
        return None
    _progress(ctx, "Choosing the profile and template")
    tool = resolve_tool_def(narrowed, ctx.config.guideline_set)
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": prompts.resolution_message(
                prompt,
                narrowed,
                requested_set=requested_set,
                requested_type=requested_type,
            ),
        }
    ]

    for attempt in range(_MAX_RESOLUTION_RETRIES + 1):
        choice = _resolution_turn(ctx, messages, tool)
        if choice is None:
            return None  # `_resolution_turn` already recorded why
        tool_use_id, chosen_set, chosen_type, reason = choice
        # Checked against `narrowed`, not the whole catalogue: it already
        # carries what the request fixed, so a model that wandered off a named
        # document type is caught here rather than trusted to have kept it.
        if chosen_type in narrowed.get(chosen_set, []):
            trace.resolution_reason = reason
            return chosen_set, chosen_type
        if attempt == _MAX_RESOLUTION_RETRIES:
            break
        # As a tool_result, not as plain user text: the assistant turn just
        # added carries a pending tool_use, and the API requires it be
        # answered before the next turn.
        _append_tool_error(
            messages,
            tool_use_id,
            prompts.resolution_retry_message(
                chosen_set, chosen_type, narrowed.get(chosen_set, [])
            ),
        )
    _unresolvable(
        ctx, "could not settle a guideline set and document type that exist together"
    )
    return None


def _narrow(
    catalogue: dict[str, list[str]],
    requested_set: str | None,
    requested_type: str | None,
) -> dict[str, list[str]]:
    """The catalogue reduced to what the request left open.

    Whatever the request named is not up for decision, so it is removed from
    the choice rather than merely asked for in prose: a named set leaves one
    set, and a named type leaves that type on every set that can write it.
    Empty means nothing configured can satisfy what was named.
    """
    sets = {requested_set: catalogue[requested_set]} if requested_set else catalogue
    if requested_type is None:
        return dict(sets)
    return {
        name: [requested_type]
        for name, types in sets.items()
        if requested_type in types
    }


def _unresolvable(ctx: _RunContext, reason: str) -> None:
    """Record why the run has nothing to write against, and give up on it."""
    ctx.unresolved = reason
    ctx.trace.run.notes.append(reason)
    return None


def _resolution_turn(
    ctx: _RunContext, messages: list[dict[str, object]], tool: dict[str, object]
) -> tuple[str, str, str, str] | None:
    """One forced `choose_guideline_set` call, as (tool_use_id, set, type,
    reason). None on an API or shape failure, with the reason noted."""
    trace: TraceBuilder = ctx.trace
    try:
        with trace.run.span("model_turn:resolve"):
            resp = _model_turn(ctx, messages, force_tool=RESOLVE_TOOL, tools=[tool])
    except Exception as exc:  # noqa: BLE001 — terminal API error after backoff
        _unresolvable(ctx, f"guideline resolution failed: {exc}")
        return None
    trace.run.add_turn(resp.usage, phase="resolve")
    messages.append({"role": "assistant", "content": resp.content})

    tool_use = _first_tool_use(resp)
    if tool_use is None or tool_use.name != RESOLVE_TOOL:
        _unresolvable(ctx, "the run did not choose a guideline set")
        return None
    data = dict(tool_use.input or {})
    chosen_set = str(data.get("guideline_set") or "").strip()
    chosen_type = str(data.get("document_type") or "").strip()
    if not chosen_set or not chosen_type:
        _unresolvable(ctx, "the run's guideline choice was incomplete")
        return None
    return tool_use.id, chosen_set, chosen_type, str(data.get("reason") or "").strip()


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #


def _recon(ctx: _RunContext) -> Any:
    """The opening wide map of the request. Counts toward the op cap, and its
    ids count as retrieved — the map is how a run finds what to hydrate."""
    trace: TraceBuilder = ctx.trace
    args = {"query": ctx.prompt, "limit": ctx.config.limits.recon_k, "decompose": True}
    _progress(ctx, "Surveying the knowledge base")
    if not ctx.substrate.has("search_statements"):
        trace.run.notes.append("recon skipped: search_statements not available")
        return []
    try:
        with trace.run.span("recon"):
            recon = ctx.substrate.call("search_statements", args)
        trace.run.record_tool_call(
            "search_statements", args, recon, ok=True, counts_as_op=True
        )
        ctx.successful_reads += 1
        found = _note_retrieved(ctx, recon, prompts.format_recon(recon))
        ctx.opening_media.append(_offer_media(ctx, found))
        return recon
    except SubstrateError as exc:
        trace.run.record_tool_call(
            "search_statements", args, None, ok=False, counts_as_op=True, error=str(exc)
        )
        trace.run.notes.append(f"recon failed: {exc}")
        return []


def _read_anchor(ctx: _RunContext, entity_id: str) -> prompts.Anchor | None:
    """The concept the document is about: its names and every statement that
    mentions it, read by the harness before the first writing turn so that
    coverage starts from the concept rather than from free-text search. Its
    statements count as retrieved, so the writer may cite them directly."""
    trace: TraceBuilder = ctx.trace
    _progress(ctx, "Reading the concept the document is about")
    if not (ctx.substrate.has("get_entity") and ctx.substrate.has("list_statements")):
        trace.run.notes.append("anchor skipped: get_entity or list_statements missing")
        return None
    statements: list[dict[str, Any]] = []
    total = 0
    try:
        args: dict[str, Any] = {"id": entity_id}
        entity = ctx.substrate.call("get_entity", args)
        trace.run.record_tool_call(
            "get_entity", args, entity, ok=True, counts_as_op=True
        )
        if not isinstance(entity, dict) or entity.get("missing"):
            trace.run.notes.append(f"anchor {entity_id} not found")
            return None
        while len(statements) < _MAX_ANCHOR_STATEMENTS:
            args = {
                "entity_id": entity_id,
                "limit": _ANCHOR_PAGE,
                "offset": len(statements),
            }
            page = ctx.substrate.call("list_statements", args)
            trace.run.record_tool_call(
                "list_statements", args, page, ok=True, counts_as_op=True
            )
            rows = page.get("statements") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                break
            total = int(page.get("total") or 0)
            statements.extend(row for row in rows if isinstance(row, dict))
            if len(rows) < _ANCHOR_PAGE or len(statements) >= total:
                break
    except SubstrateError as exc:
        trace.run.notes.append(f"anchor read failed: {exc}")
        return None
    ctx.successful_reads += 1
    context = _concept_context(ctx, entity_id)
    anchor = prompts.Anchor(
        entity_id=entity_id,
        names=[
            str(name["text"])
            for name in entity.get("names") or []
            if isinstance(name, dict) and "text" in name
        ],
        description=str(entity.get("description") or ""),
        statements=statements,
        total=max(total, len(statements)),
        context=context,
        pages=_existing_pages(ctx, entity_id, context) if context is not None else [],
    )
    # A flow start beyond the listed page is shown with its text all the same.
    shown = [
        statements,
        [{"id": start.statement_id} for start in context.flow_starts]
        if context is not None
        else [],
    ]
    found = _note_retrieved(ctx, shown, prompts.format_anchor(anchor))
    ctx.opening_media.append(_offer_media(ctx, found, (entity_id,)))
    return anchor


def _concept_context(ctx: _RunContext, entity_id: str) -> reads.ConceptContext | None:
    """Where the concept's flows start and which concepts surround it.
    Best-effort: the brief still lists the concept's statements without it."""
    trace: TraceBuilder = ctx.trace
    if not ctx.substrate.has(reads.CONTEXT_CALL):
        return None
    args = {"entity_id": entity_id}
    try:
        raw = ctx.substrate.call(reads.CONTEXT_CALL, args)
    except SubstrateError as exc:
        trace.run.notes.append(f"anchor context read failed: {exc}")
        return None
    trace.run.record_tool_call(
        reads.CONTEXT_CALL, args, raw, ok=True, counts_as_op=True
    )
    return reads.ConceptContext.model_validate(raw)


def _existing_pages(
    ctx: _RunContext, entity_id: str, context: reads.ConceptContext
) -> list[reads.ExistingPage]:
    """The documents this profile already holds about the concepts around the
    anchor, so the writer links to them instead of repeating them.
    Best-effort, as the context is."""
    surrounding = [
        concept
        for concept in dict.fromkeys(
            [
                *(link.entity_id for link in context.related),
                *(concept.entity_id for concept in context.more_specific),
                *(concept.entity_id for concept in context.named_together),
            ]
        )
        if concept != entity_id
    ]
    if not surrounding or not ctx.substrate.has(reads.PAGES_CALL):
        return []
    args = {
        "guideline_set": ctx.guideline_set,
        "document_type": ctx.document_type,
        "entity_ids": surrounding,
        "limit": _MAX_EXISTING_PAGES,
    }
    try:
        raw = ctx.substrate.call(reads.PAGES_CALL, args)
    except SubstrateError as exc:
        ctx.trace.run.notes.append(f"existing pages read failed: {exc}")
        return []
    ctx.trace.run.record_tool_call(
        reads.PAGES_CALL, args, raw, ok=True, counts_as_op=True
    )
    return reads.EXISTING_PAGES.validate_python(raw)


def _progress(ctx: _RunContext, activity: str) -> None:
    """Report what the run is doing. Best-effort: a progress sink that fails
    must not end the run it is describing."""
    if ctx.on_progress is None:
        return
    try:
        ctx.on_progress(
            ctx.trace.progress(
                activity,
                elapsed_s=time.monotonic() - ctx.start,
                retrieved=len(ctx.retrieved_ids),
            )
        )
    except Exception:  # noqa: BLE001 — progress is advisory
        _LOG.warning("documentation run progress was not recorded", exc_info=True)


def _dispatch_read(
    name: str, arguments: dict[str, JsonValue], ctx: _RunContext
) -> ReadResult:
    """Execute one substrate read and feed its result back.

    Only a successful read adds to `retrieved_ids`, which is what the emit
    gate checks citations against: absence and failure are reported to the
    model, never fabricated into an empty success it could then cite.
    """
    trace: TraceBuilder = ctx.trace
    if name not in READ_TOOLS or not ctx.substrate.has(name):
        trace.run.record_tool_call(
            name, arguments, None, ok=False, counts_as_op=True, error="unknown tool"
        )
        return ReadResult(content=f"unknown tool: {name}", error=True)
    _progress(ctx, f"Reading: {name}")
    try:
        with trace.run.span(f"tool:{name}"):
            result = ctx.substrate.call(name, arguments)
    except SubstrateError as exc:
        trace.run.record_tool_call(
            name, arguments, None, ok=False, counts_as_op=True, error=str(exc)
        )
        return ReadResult(content=_serialize({"error": str(exc)}), error=True)
    trace.run.record_tool_call(name, arguments, result, ok=True, counts_as_op=True)
    ctx.successful_reads += 1
    sent = _serialize(result)
    found = _note_retrieved(ctx, result, sent)
    return ReadResult(content=sent + _offer_media(ctx, found), error=False)


def _note_retrieved(ctx: _RunContext, result: Any, sent: str) -> set[str]:
    """Record which statements this read actually put in front of the model,
    and return those it is the first to.

    Two filters, and both matter. The structural one (`collect_statement_ids`)
    takes only `id` keys, so a link's `to_id` — a pointer to something not
    fetched — is not counted as read. The second is an identity test over the
    text actually sent, because a large result is truncated on its way into the
    conversation: an id past the cut never reached the model. A substring test
    is wrong because a longer id sharing its prefix could vouch for one that was
    cut, letting a citation the model could only have guessed pass the emit gate.
    """
    seen: set[str] = set()
    collect_statement_ids(result, seen)
    found = set(ids_present_in(sent, seen)) - ctx.retrieved_ids
    ctx.retrieved_ids.update(found)
    return found


def _offer_media(
    ctx: _RunContext, statement_ids: Iterable[str], entity_ids: Iterable[str] = ()
) -> str:
    """Tell the writer about media attached to what it just read that its
    audience may see. Best-effort: a run without media still writes."""
    if ctx.media_lookup is None:
        return ""
    try:
        found = ctx.media_lookup.offers(
            statement_ids, entity_ids, ctx.audience, ctx.locale
        )
    except Exception as exc:  # noqa: BLE001 — media is optional to a run
        ctx.trace.run.notes.append(f"media lookup failed: {exc}")
        return ""
    missing = "".join(
        prompts.missing_variant_note(item)
        for item in found
        if isinstance(item, media.MissingVariant)
    )
    fresh = [
        offer
        for offer in found
        if isinstance(offer, media.Offer) and offer.id not in ctx.offered_media
    ]
    if not fresh:
        return missing
    ctx.offered_media.update((offer.id, offer) for offer in fresh)
    ctx.trace.run.notes.append(
        "offered media " + ", ".join(offer.id for offer in fresh)
    )
    return prompts.media_offer_note(fresh) + missing


def _handle_gap(tool_use: ai.ToolUse, ctx: _RunContext) -> None:
    """File one knowledge gap. Never terminal, never fatal: a gap store that
    refuses is reported back to the model and the run keeps writing."""
    trace: TraceBuilder = ctx.trace
    arguments = dict(tool_use.input or {})
    text = str(arguments.get("text") or "").strip()
    if not text:
        trace.run.record_tool_call(
            GAP_TOOL, arguments, None, ok=False, counts_as_op=False, error="empty text"
        )
        _append_tool_error(
            ctx.messages, tool_use.id, "report_knowledge_gap needs a non-empty text."
        )
        return
    _progress(ctx, "Filing a knowledge gap")
    try:
        with trace.run.span(f"tool:{GAP_TOOL}"):
            result = ctx.report_gap(text)
    except Exception as exc:  # noqa: BLE001 — a gap store failure is not fatal
        trace.run.record_tool_call(
            GAP_TOOL, arguments, None, ok=False, counts_as_op=True, error=str(exc)
        )
        _append_tool_result(
            ctx.messages, tool_use.id, _serialize({"error": str(exc)}), is_error=True
        )
        return
    trace.run.record_tool_call(GAP_TOOL, arguments, result, ok=True, counts_as_op=True)
    gap_id = result.get("gap_id") if isinstance(result, dict) else None
    trace.reported_gaps.append(f"{gap_id or '(unknown id)'} :: {text}")
    ctx.gaps.append(text)
    _append_tool_result(ctx.messages, tool_use.id, _serialize(result), is_error=False)


def _handle_emit(
    tool_use: ai.ToolUse, ctx: _RunContext, *, degraded: bool
) -> DocgenResult | None:
    """Terminal: `emit_document`, gated on grounding. Returns a result to
    finish, or None to keep looping after a re-prompt."""
    trace: TraceBuilder = ctx.trace
    try:
        emitted = dict(tool_use.input or {})
        title, body, ids, gaps = parse_emit_input(emitted)
        definitions = parse_emit_flows(emitted)
    except ValueError as exc:
        if ctx.malformed_retries < _MAX_MALFORMED_RETRIES and not degraded:
            ctx.malformed_retries += 1
            _append_tool_error(
                ctx.messages, tool_use.id, prompts.malformed_retry_message(str(exc))
            )
            return None
        trace.run.notes.append(f"emit_document malformed: {exc}")
        return _nothing(ctx, f"the emitted document was malformed: {exc}")

    problem, drawn = _submission_problem(ctx, title, body, ids, definitions)
    if problem is not None:
        trace.refused_emits.append(problem)
        if ctx.emit_blocks < _MAX_EMIT_BLOCKS and not degraded:
            ctx.emit_blocks += 1
            _append_tool_error(
                ctx.messages, tool_use.id, prompts.emit_block_message(problem)
            )
            return None
        return _nothing(ctx, f"the document was not recorded: {problem}")

    trace.declared_gaps = list(gaps)
    if degraded:
        trace.run.degraded = True
    ids = _with_flow_statements(ids, drawn)
    links, _unmatched = _resolve_links(ctx, body)
    review = _review(ctx, title, body, ids, drawn)
    if review is None:
        # The reviewer is the gate between generated text and the registry.
        # A gate that could not run is closed, never treated as an implicit
        # pass merely because the writer produced grounded text.
        return _nothing(ctx, f"the document could not be reviewed: {ctx.review_error}")
    if not review.passed:
        if review.attempts <= _MAX_REVIEW_RETRIES and not degraded:
            # This replacement discards the pending emit_document tool_use
            # with the old conversation, so it needs no tool_result. Keeping
            # either would also keep the reasoning the findings contradict.
            ctx.messages = [
                {
                    "role": "user",
                    "content": prompts.review_retry_message(
                        prompt=ctx.prompt,
                        title=title,
                        body=body,
                        flows=drawn,
                        statement_ids=ids,
                        exposure_findings=review.exposure.findings,
                        conformance_findings=review.conformance.findings,
                    ),
                }
            ]
            # A fresh context gets fresh allowances for failures that belong
            # to message history, while the run-wide operation budget stays.
            ctx.nudged = False
            ctx.emit_blocks = 0
            ctx.malformed_retries = 0
            return None
        return _nothing(
            ctx,
            _review_refusal_reason(review),
            review=review,
            title=title,
            body=body,
            cited=ids,
            links=links,
            flows=drawn,
        )
    # Guideline resolution runs before the first writing turn.
    assert ctx.guideline_set is not None and ctx.document_type is not None
    return DocumentWritten(
        slug=_slug(title),
        title=title,
        body=body,
        statement_ids=ids,
        cited_statements=ctx.cited_statements,
        concept_links=links,
        flows=drawn,
        guideline_set=ctx.guideline_set,
        document_type=ctx.document_type,
        review=review,
        gaps=_merged_gaps(ctx, gaps),
        trace=_build_trace(ctx, "document_written", cited=ids),
    )


def _review(
    ctx: _RunContext,
    title: str,
    body: str,
    ids: list[str],
    flows: Sequence[StoredFlow] = (),
) -> ReviewRecord | None:
    """Put one grounded document through an isolated reviewer context.

    Statement hydration is a deterministic harness read. The reviewer gets no
    substrate tools and no writer messages, so it can inspect the document's
    footing without inheriting how the writer justified it.
    """
    trace: TraceBuilder = ctx.trace
    _progress(ctx, "Reviewing the document")
    statements: Any | None = None
    args = {"ids": ids}
    if not ctx.substrate.has("get_statements"):
        trace.run.notes.append(
            "review statement hydration skipped: get_statements not available"
        )
    else:
        try:
            with trace.run.span("review:get_statements"):
                statements = ctx.substrate.call("get_statements", args)
            trace.run.record_tool_call(
                "get_statements", args, statements, ok=True, counts_as_op=True
            )
            ctx.cited_statements = _statement_texts(statements)
        except Exception as exc:  # noqa: BLE001 — review hydration is best-effort
            trace.run.record_tool_call(
                "get_statements",
                args,
                None,
                ok=False,
                counts_as_op=True,
                error=str(exc),
            )
            trace.run.notes.append(f"review statement hydration failed: {exc}")

    check_exposure = bool((ctx.exposure or "").strip()) or ctx.audience is not None
    # Guideline resolution runs before the first writing turn.
    assert ctx.guideline_set is not None and ctx.document_type is not None
    system = prompts.build_review_system_prompt(
        instructions=ctx.review_instructions,
        guideline_set=ctx.guideline_set,
        document_type=ctx.document_type,
        exposure=ctx.exposure,
        template=ctx.template,
        audience=ctx.audience,
        locale=ctx.locale,
    )
    messages = [
        {
            "role": "user",
            "content": prompts.review_message(
                prompt=ctx.prompt,
                title=title,
                body=body,
                statements=statements,
                placed_media=_placed(ctx, body),
                placed_flows=flows,
            ),
        }
    ]
    try:
        with trace.run.span("model_turn:review"):
            resp = _model_turn(
                ctx,
                messages,
                force_tool=REVIEW_TOOL,
                tools=[review_tool_def(check_exposure=check_exposure)],
                system=system,
            )
    except Exception as exc:  # noqa: BLE001 — a failed gate stays closed
        ctx.review_error = f"review model error: {exc}"
        trace.run.notes.append(ctx.review_error)
        return None
    trace.run.add_turn(resp.usage, phase="review")

    tool_use = _first_tool_use(resp)
    if tool_use is None or tool_use.name != REVIEW_TOOL:
        ctx.review_error = "the reviewer did not record a review"
        trace.run.notes.append(ctx.review_error)
        return None
    try:
        exposure, conformance = parse_review_input(
            dict(tool_use.input or {}), check_exposure=check_exposure
        )
    except (TypeError, ValueError) as exc:
        ctx.review_error = f"the review was malformed: {exc}"
        trace.run.notes.append(ctx.review_error)
        return None

    passed = exposure.status in ("pass", "unchecked") and (conformance.status == "pass")
    attempt = len(trace.reviews) + 1
    record = ReviewRecord(
        exposure=exposure,
        conformance=conformance,
        attempts=attempt,
        passed=passed,
    )
    ctx.review = record
    trace.reviews.append(
        {
            "attempt": attempt,
            "exposure": exposure.model_dump(),
            "conformance": conformance.model_dump(),
            "passed": passed,
        }
    )
    return record


def _statement_texts(hydrated: Any) -> dict[str, str] | None:
    """The cited statements' text as the reviewer saw it, by id."""
    if not isinstance(hydrated, dict):
        return None
    rows = hydrated.get("statements")
    if not isinstance(rows, list):
        return None
    return {
        str(row["id"]): str(row["text"])
        for row in rows
        if isinstance(row, dict) and "id" in row and "text" in row
    }


def _emit_problem(
    title: str,
    body: str,
    ids: list[str],
    retrieved: set[str],
    visible: frozenset[str] | None = None,
) -> str | None:
    """Why this document may not be recorded, or None.

    Two of these are the issue's contract — a document resting on no
    statement ids is refused, and a claim the substrate did not supply is a
    gap to file rather than prose to invent. The id check is the structural
    half of the second: a run can only cite what it actually retrieved, so
    "I read this somewhere" cannot become provenance.
    """
    if not title:
        return "the title is blank"
    if not _slug(title):
        return "the title has no letters or digits to form a page identity from"
    if not body.strip():
        return "the body is blank"
    if not ids:
        return (
            "it carried no statement_ids. A document that rests on nothing is "
            "not recorded — cite the statements each section came from"
        )
    if visible is not None:
        hidden = [i for i in ids if i not in visible]
        if hidden:
            shown = ", ".join(sorted(hidden)[:_MAX_NAMED_IDS])
            return (
                f"it cited statement ids outside this run's audience: {shown}. "
                "Cite only statements the read tools returned"
            )
    unknown = [i for i in ids if i not in retrieved]
    if unknown:
        shown = ", ".join(sorted(unknown)[:_MAX_NAMED_IDS])
        return (
            "it cited statement ids this run never retrieved: "
            f"{shown}. Retrieve them with get_statements, or cite only what "
            "you read"
        )
    internal = sorted(
        {m.group(0).lower() for m in _INTERNAL_VOCABULARY.finditer(title + body)}
    )
    if internal:
        return (
            f"the document uses internal vocabulary: {', '.join(internal)}. "
            "Its reader never sees the knowledge base: leave out statement and "
            "concept ids and tool names, and say what is not known in the "
            "reader's terms"
        )
    return None


def _submission_problem(
    ctx: _RunContext,
    title: str,
    body: str,
    ids: list[str],
    definitions: Sequence[FlowDefinition],
) -> tuple[str | None, list[StoredFlow]]:
    """Why this submission may not be recorded, or None, with the flows its
    body places. Flows are drawn first: the statements of a flow this
    submission places count as read, for this submission only."""
    drawn, flow_problem = _draw_flows(ctx, body, definitions)
    read = ctx.retrieved_ids.union(*(flow.drawing.statement_ids for flow in drawn))
    problem = (
        _emit_problem(title, body, ids, read, ctx.visible_ids)
        or _media_problem(ctx, body)
        # One refusal for everything about flows and image placeholders, so
        # together they cost one attempt.
        or " ".join(filter(None, [flow_problem, _placeholder_problem(body)]))
        or None
    )
    return problem, drawn


def _placeholder_problem(body: str) -> str | None:
    vague = [
        placeholder.description
        for placeholder in render.image_placeholders(body)
        if len(placeholder.description.split()) < _MIN_PLACEHOLDER_WORDS
    ]
    if not vague:
        return None
    return (
        "an image placeholder does not say what to show: "
        + ", ".join(f"![{description}]({render.IMAGE_WANTED})" for description in vague)
        + f". Describe the screen and the state it is in, in at least "
        f"{_MIN_PLACEHOLDER_WORDS} words, or leave the placeholder out."
    )


def _draw_flows(
    ctx: _RunContext, body: str, definitions: Sequence[FlowDefinition]
) -> tuple[list[StoredFlow], str | None]:
    """Draw each submitted flow inside the run's audience. Every problem with
    the flows comes back in one message, so together they cost one attempt."""
    placed = render.flow_placements(body)
    if not placed and not definitions:
        return [], None
    names = [definition.name for definition in definitions]
    problems = [
        f"the body places a flow {name!r} that `flows` does not hold"
        for name in dict.fromkeys(placed)
        if name not in names
    ]
    problems += [
        f"the body places flow {name!r} {placed.count(name)} times; place it once"
        for name in dict.fromkeys(placed)
        if placed.count(name) > 1
    ]
    problems += [
        f"flow {name!r} is submitted {names.count(name)} times; give each flow "
        "its own name"
        for name in dict.fromkeys(names)
        if names.count(name) > 1
    ]
    drawn: list[StoredFlow] = []
    for definition in definitions:
        name = definition.name

        def refuse(reason: str, name: str = name) -> None:
            problems.append(f"flow {name!r} {reason}")

        if not _FLOW_NAME.fullmatch(name):
            refuse("has a name that is not lowercase letters, digits and hyphens")
        if names.count(name) > 1:
            continue
        if name not in placed:
            refuse(
                "is never placed in the body; place it with a fenced `flow` "
                "block holding its name, or leave it out"
            )
        found = _draw(ctx, definition)
        if isinstance(found, str):
            refuse(f"could not be drawn: {found}")
            continue
        for missing in found.missing:
            end = "start" if missing == definition.start else "stop"
            refuse(
                f"has a {end}, {missing}, that does not exist or that this "
                "document's audience may not see"
            )
        if found.drawing is None:
            continue
        if len(found.drawing.statement_ids) < _MIN_FLOW_STATEMENTS:
            refuse(
                f"draws fewer than {_MIN_FLOW_STATEMENTS} statements "
                f"({len(found.drawing.statement_ids)}). Preview it and choose a "
                "start that more follows from, or describe it in prose"
            )
        drawn.append(StoredFlow(**definition.model_dump(), drawing=found.drawing))
    if not problems:
        return drawn, None
    return [], "its flows cannot be stored: " + "; ".join(problems) + "."


def _draw(ctx: _RunContext, definition: FlowDefinition) -> reads.DrawnFlow | str:
    """One flow drawn by the harness, or why it could not be."""
    if not ctx.substrate.has(reads.DRAW_CALL):
        return "this run cannot draw flows"
    args = {"start": definition.start, "stop": definition.stop}
    try:
        raw = ctx.substrate.call(reads.DRAW_CALL, args)
    except SubstrateError as exc:
        ctx.trace.run.record_tool_call(
            reads.DRAW_CALL, args, None, ok=False, counts_as_op=True, error=str(exc)
        )
        return str(exc)
    ctx.trace.run.record_tool_call(
        reads.DRAW_CALL, args, raw, ok=True, counts_as_op=True
    )
    return reads.DrawnFlow.model_validate(raw)


def _with_flow_statements(ids: list[str], flows: Sequence[StoredFlow]) -> list[str]:
    """The cited statements with every statement a placed flow draws."""
    drawn = [
        statement_id for flow in flows for statement_id in flow.drawing.statement_ids
    ]
    return list(dict.fromkeys([*ids, *drawn]))


def _resolve_links(ctx: _RunContext, body: str) -> tuple[list[StoredLink], list[str]]:
    """The body's concept links matched, ignoring case, against the names and
    aliases of concepts the run's audience may see, and the names as written
    that matched no concept or more than one. Those are not refused: such a
    link reads as its text, and the run's notes name it."""
    names = list(dict.fromkeys(link.name for link in render.concept_links(body)))
    if not names:
        ctx.trace.unmatched_links = []
        return [], []
    resolved: dict[str, str] = {}
    if ctx.substrate.has(reads.LINKS_CALL):
        try:
            resolved = ctx.substrate.call(reads.LINKS_CALL, {"names": names})
        except SubstrateError as exc:
            ctx.trace.run.notes.append(f"concept links were not resolved: {exc}")
    unmatched = [name for name in names if name not in resolved]
    note_unmatched_links(ctx, unmatched)
    return (
        [
            StoredLink(name=name, entity_id=resolved[name])
            for name in names
            if name in resolved
        ],
        unmatched,
    )


def note_unmatched_links(ctx: _RunContext, unmatched: Sequence[str]) -> None:
    ctx.trace.unmatched_links = list(unmatched)
    if unmatched:
        ctx.trace.run.notes.append(unmatched_links_note(unmatched))


def unmatched_links_note(names: Sequence[str]) -> str:
    return (
        "concept links that match no concept, or more than one, and read as "
        "plain text: " + ", ".join(f"[[{name}]]" for name in names)
    )


def _placed(ctx: _RunContext, body: str) -> list[media.Offer]:
    return [
        ctx.offered_media[item]
        for item in media.referenced(body)
        if item in ctx.offered_media
    ]


def _media_problem(ctx: _RunContext, body: str) -> str | None:
    """Why the media this body places may not stand, or None. The writer may
    place only what it was offered."""
    images = media.IMAGE.findall(body)
    if len(images) != len(media.REFERENCE.findall(body)):
        return (
            "it refers to media outside an image. Place media only as "
            "![what it shows](media:med_…)"
        )
    if any(not alt.strip() for alt, _item in images):
        return "an image has no alt text. Say what each image shows in its alt text"
    allowed = {item.id for item in _placed(ctx, body)}
    unknown = [item for item in media.referenced(body) if item not in allowed]
    if unknown:
        shown = ", ".join(unknown[:_MAX_NAMED_IDS])
        return (
            f"it places media this run did not offer: {shown}. Place only "
            "media listed as AVAILABLE MEDIA after a read"
        )
    return None


def _forced_finalize(reason: str, ctx: _RunContext) -> DocgenResult:
    """Last resort: force one `emit_document`, still gated. A budget cap is a
    reason to stop gathering, never a reason to record a groundless page."""
    trace: TraceBuilder = ctx.trace
    trace.run.forced_finalize = reason
    trace.run.degraded = True
    ctx.messages.append(
        {"role": "user", "content": prompts.forced_finalize_message(reason)}
    )
    try:
        with trace.run.span("model_turn:forced"):
            resp = _model_turn(ctx, ctx.messages, force_tool=EMIT_TOOL)
        trace.run.add_turn(resp.usage, phase="forced")
        tool_use = _first_tool_use(resp)
        if tool_use is not None and tool_use.name == EMIT_TOOL:
            result = _handle_emit(tool_use, ctx, degraded=True)
            if result is not None:
                return result
        else:
            trace.run.notes.append("forced finalize: model did not emit a document")
    except Exception as exc:  # noqa: BLE001
        trace.run.notes.append(f"forced finalize failed: {exc}")
    failure = f"no document could be grounded before the run ended ({reason})"
    if reason == "api_error" and ctx.model_error:
        failure += f": {ctx.model_error}"
    return _nothing(ctx, failure)


# --------------------------------------------------------------------------- #
# Outcome builders
# --------------------------------------------------------------------------- #


def _nothing(
    ctx: _RunContext,
    reason: str,
    *,
    review: ReviewRecord | None = None,
    title: str | None = None,
    body: str | None = None,
    cited: list[str] | None = None,
    links: Sequence[StoredLink] = (),
    flows: Sequence[StoredFlow] = (),
) -> NothingWritten:
    carried_review = review if review is not None else ctx.review
    return NothingWritten(
        reason=reason,
        guideline_set=ctx.guideline_set,
        document_type=ctx.document_type,
        review=carried_review,
        title=title,
        body=body,
        concept_links=list(links),
        flows=list(flows),
        gaps=list(ctx.gaps),
        trace=_build_trace(ctx, "nothing_written", cited=cited or []),
    )


def _review_refusal_reason(record: ReviewRecord) -> str:
    """Render bounded, actionable review findings for the run-row error."""
    details = []
    for name, check in (
        ("exposure", record.exposure),
        ("conformance", record.conformance),
    ):
        if check.status != "fail":
            continue
        for finding in check.findings:
            details.append(f"{name}: {finding.where} — {finding.problem}")
    shown = details[:_MAX_REVIEW_FINDINGS]
    suffix = "" if len(details) <= len(shown) else "; additional findings omitted"
    return "the document failed review: " + "; ".join(shown) + suffix


def _merged_gaps(ctx: _RunContext, declared: list[str]) -> list[str]:
    """Everything the run says the substrate could not supply: what it filed
    as it went, plus anything the emit declared that it did not file."""
    out = list(ctx.gaps)
    out.extend(g for g in declared if g not in out)
    return out


def _build_trace(
    ctx: _RunContext, outcome: str, *, cited: list[str]
) -> dict[str, object]:
    trace: TraceBuilder = ctx.trace
    latency_ms = (time.monotonic() - ctx.start) * 1000.0
    record = trace.build(
        outcome=outcome,
        latency_ms=latency_ms,
        grounding={
            "successful_reads": ctx.successful_reads,
            "retrieved_ids": len(ctx.retrieved_ids),
            "cited_ids": len(cited),
            "gaps_filed": len(trace.reported_gaps),
        },
        cited=cited,
    )
    tracing.emit_trace(
        trace.run.spans,
        kind="docgen",
        record=record,
    )
    return record


# --------------------------------------------------------------------------- #
# Slug
# --------------------------------------------------------------------------- #


def _slug(title: str) -> str:
    """The page's stable identity, derived from its title.

    Derived rather than chosen because the store keys a document on it: two
    runs told to document the same topic should land on the same page, and
    that is likelier to survive if it follows from the title than if a model
    has to reinvent a naming convention. `\\w` keeps non-ASCII letters, so a
    non-English title still yields an identity rather than an empty string.
    """
    cleaned = re.sub(r"[^\w]+", "-", title.lower(), flags=re.UNICODE)
    return cleaned.replace("_", "-").strip("-")[:_MAX_SLUG_CHARS].strip("-")


# --------------------------------------------------------------------------- #
# Model call + message helpers
# --------------------------------------------------------------------------- #


def _model_turn(
    ctx: _RunContext,
    messages: Sequence[Mapping[str, object]],
    *,
    force_tool: str | None,
    tools: Sequence[Mapping[str, object]] | None = None,
    system: str | None = None,
) -> ai.ModelResponse:
    with ai.usage.attributed("docgen"):
        return model_turn(
            ai.ToolTask(
                system=ctx.system_prompt if system is None else system,
                messages=messages,
                tools=tools if tools is not None else ctx.tools,
                force_tool=force_tool,
            ),
            ctx.config,
            client=ctx.client,
            cache=True,
        )
