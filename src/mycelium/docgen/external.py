"""Documentation written by an outside agent instead of a server model.

With External agent selected for documentation, a run queues an
`agent_tasks` task rather than starting a model loop. The agent gets what the
loop's writer would: the system prompt built from the doctrine and the
profile's guidance, exposure rules and template, and the opening message
with the anchor and recon reads. Those come from the loop's own `_open`, so
the brief cannot drift from an internal run's.

Every read goes through `read`, inside the profile's audience boundary
(`audience_scope`), and is recorded as the internal loop records its reads.
A submission is the `emit_document` input and passes the loop's gates: it
cites only statements this task read and its audience may see, uses no
internal vocabulary and places only media it was offered. A grounded document
is then reviewed, by the server's reviewer on the documentation provider or,
when the setting says so, by an agent that claims the review task. Refusals
come back as findings, as many times as the internal loop allows, and the
brief then carries the refused document so whoever takes the task up revises
it. What is
finally kept or refused is recorded by the same code that records an internal
run (`doc_runs.record_result`).
"""

from __future__ import annotations

import dataclasses
import sqlite3
import time
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, JsonValue, TypeAdapter

from .. import (
    admission,
    agent_tasks,
    ai,
    ai_prompts,
    audience_scope,
    documentation_profiles,
    media,
    product_settings,
    store,
)
from ..agent_tasks import Finding, ReadResult, Submitted, Task
from ..agentloop import RunTrace
from ..ask.substrate import InProcessSubstrate
from ..model_settings import AgentReview
from . import loop, prompts, reads
from .config import DOCTRINE_NAME, DocgenConfig
from .schema import (
    DocgenResult,
    DocumentWritten,
    FlowDefinition,
    NothingWritten,
    RefusedDraft,
    ReviewCheck,
    ReviewRecord,
    RevisionTarget,
    StoredFlow,
    StoredLink,
    TranslationSource,
)
from .tools import (
    _EMIT_SCHEMA,
    READ_TOOLS,
    emit_tool_def,
    parse_emit_flows,
    parse_emit_input,
    parse_review_input,
    review_tool_def,
)
from .trace import ReviewNote, TraceBuilder

_json = TypeAdapter(dict[str, JsonValue])


class Request(BaseModel):
    """What the run was asked, kept on its task until the work is done."""

    run_id: str
    prompt: str
    guideline_set: str
    document_type: str
    locale: str | None = None
    translation: TranslationSource | None = None
    #: The anchor the request named.
    anchor_entity_id: str | None
    #: The concept the writer starts from, also for a revision.
    writer_anchor: str | None
    target: RevisionTarget | None
    review_notes: list[ReviewNote]
    #: What the run this one retries submitted and had refused.
    refused_draft: RefusedDraft | None = None
    review: AgentReview
    #: The server reviewer's model, captured with the request.
    provider: ai.Provider
    model: str
    reasoning_effort: ai.ReasoningEffort | None

    def language(
        self, profiles: documentation_profiles.CatalogueSnapshot
    ) -> str | None:
        # A queued task from before document locales used the profile default.
        if "locale" not in self.model_fields_set:
            self.locale = profiles.locale(self.guideline_set)
        return self.locale

    def language_fields(self, ctx: loop._RunContext) -> dict[str, JsonValue]:
        return {
            "locale": ctx.locale,
            "source_document_id": self.translation.document_id
            if self.translation
            else None,
            "source_revision": self.translation.revision if self.translation else None,
        }


class Pending(BaseModel):
    """A grounded document waiting for an agent's review."""

    title: str
    body: str
    statement_ids: list[str]
    gaps: list[str]
    concept_links: list[StoredLink] = []
    flows: list[StoredFlow] = []
    #: Concept links as written that matched no concept, or more than one.
    unmatched_links: list[str] = []


class WritingState(BaseModel):
    request: Request
    #: The brief's first message as the opening built it, before any refused
    #: submission was added to it.
    opening_input: str = ""
    #: What the opening reads put in front of the writer.
    opening: list[str] = []
    #: What the current claimant has read, the opening included.
    retrieved: list[str] = []
    offered_media: list[str] = []
    reader: str | None = None
    emit_blocks: int = 0
    malformed: int = 0
    #: Documents put to a reviewer and refused.
    reviews: int = 0
    pending: Pending | None = None


class ReviewState(BaseModel):
    writer_task: str
    check_exposure: bool
    cited_statements: dict[str, str] | None
    malformed: int = 0


def _dump(model: BaseModel) -> dict[str, JsonValue]:
    return _json.validate_python(model.model_dump(mode="json"))


# --- queueing ------------------------------------------------------------------


def queue(conn: sqlite3.Connection, request: Request) -> str:
    """Queue the writing task for an admitted run."""
    return agent_tasks.create(
        conn,
        "documentation",
        subject_id=request.run_id,
        state=_dump(WritingState(request=request)),
    )


# --- context -------------------------------------------------------------------


def _config(request: Request) -> DocgenConfig:
    return DocgenConfig(
        limits=product_settings.get(product_settings.DocgenSettings),
        provider=request.provider,
        model=request.model,
        reasoning_effort=request.reasoning_effort,
    )


def _open(request: Request) -> loop._RunContext | NothingWritten:
    config = _config(request)
    instructions = ai_prompts.resolve(DOCTRINE_NAME)
    review_instructions = ai_prompts.resolve("document_review")
    profiles = documentation_profiles.capture()
    return loop._open(
        request.prompt,
        requested_set=request.guideline_set,
        requested_type=request.document_type,
        client=None,
        substrate=reads.DocumentationSubstrate(InProcessSubstrate()),
        report_gap=loop._default_gap_reporter,
        config=config,
        doctrine_text=instructions.text,
        doctrine_note=instructions.note,
        catalogue=profiles.catalogue(),
        load_texts=profiles.texts,
        revision_target=request.target,
        translation=request.translation,
        review_instructions=review_instructions.text,
        anchor_entity_id=request.writer_anchor,
        run_id=request.run_id,
        load_audience=profiles.audience,
        load_locale=lambda _: request.language(profiles),
        scope_reader=loop._scope_reader,
        review_notes=request.review_notes,
        media_lookup=media,
        refused_draft=request.refused_draft,
    )


def _resume(state: WritingState) -> loop._RunContext:
    """The run context of an earlier call, rebuilt for this one. The scope is
    captured again, so a statement whose label narrowed since is no longer
    readable or citable."""
    request = state.request
    profiles = documentation_profiles.capture()
    audience = profiles.audience(request.guideline_set)
    locale = request.language(profiles)
    if audience is None:
        raise ValueError(
            f"profile '{request.guideline_set}' writes for an audience that is "
            "no longer configured"
        )
    _guidance, exposure, template = profiles.texts(
        request.guideline_set, request.document_type
    )
    config = _config(request)
    scoped = audience_scope.scoped(
        reads.DocumentationSubstrate(InProcessSubstrate()), audience
    )
    ctx = loop._RunContext(
        prompt=request.prompt,
        client=None,
        substrate=scoped,
        report_gap=loop._default_gap_reporter,
        config=config,
        trace=TraceBuilder(
            run=RunTrace.for_config(config),
            run_id=request.run_id,
            prompt=request.prompt,
            requested_set=request.guideline_set,
            requested_type=request.document_type,
        ),
        start=time.monotonic(),
        review_instructions=ai_prompts.resolve("document_review").text,
        guideline_set=request.guideline_set,
        document_type=request.document_type,
        exposure=exposure,
        template=template,
        retrieved_ids=set(state.retrieved),
        visible_ids=scoped.scope.statement_ids,
        audience=audience,
        media_lookup=media,
        locale=locale,
        offered_media=media.placeable(state.offered_media, audience, locale),
    )
    if request.translation is not None:
        if not loop._source_visible(ctx, request.translation):
            raise ValueError(
                "The translation source is outside the profile's audience."
            )
        ctx.prompt = loop._translation_prompt(request.prompt, request.translation)
    return ctx


def _keep_reads(state: WritingState, ctx: loop._RunContext) -> None:
    state.retrieved = sorted(ctx.retrieved_ids)
    state.offered_media = sorted(ctx.offered_media)


# --- claiming ------------------------------------------------------------------


def prepare(task: Task, claimant: str) -> Task | None:
    """Ready a just-claimed writing task: build its brief on the first claim,
    and start a new claimant's reads from the opening ones. None when the
    run cannot be written at all; it is recorded as such."""
    from .. import drafts_store

    conn = drafts_store.connection()
    state = WritingState.model_validate(task.state)
    brief = task.brief
    if brief is None:
        opened = _open(state.request)
        if isinstance(opened, NothingWritten):
            _close(task, state, opened)
            return None
        brief = _brief(opened, state.request)
        state.opening = sorted(opened.retrieved_ids)
        state.offered_media = sorted(opened.offered_media)
    elif state.request.translation is not None:
        # A reissued brief can outlive an audience grant.
        try:
            _resume(state)
        except ValueError as exc:
            _give_up(task, state, str(exc))
            return None
    if state.reader != claimant:
        state.reader = claimant
        state.retrieved = list(state.opening)
    agent_tasks.save(conn, task.id, brief=brief, state=_dump(state))
    return agent_tasks.get(conn, task.id)


def _brief(ctx: loop._RunContext, request: Request) -> dict[str, JsonValue]:
    request_message = ctx.messages[0]["content"]
    assert isinstance(request_message, str)
    reads = [tool for tool in ctx.tools if tool["name"] in READ_TOOLS]
    return _json.validate_python(
        {
            "protocol": agent_tasks.PROTOCOL,
            "instructions": ctx.system_prompt,
            "input": request_message,
            "read_tools": reads,
            "result": emit_tool_def()["description"],
            "result_schema": _EMIT_SCHEMA,
            "guideline_set": ctx.guideline_set,
            "document_type": ctx.document_type,
            **request.language_fields(ctx),
            "profile": _profile(ctx),
            "audience": None
            if ctx.audience is None
            else {
                "id": ctx.audience.id,
                "name": ctx.audience.name,
                "scope": ctx.audience.scope,
            },
        }
    )


def _profile(ctx: loop._RunContext) -> JsonValue:
    assert ctx.guideline_set is not None
    return documentation_profiles.brief(
        ctx.guideline_set, ctx.document_type
    ).model_dump(mode="json")


# --- reading -------------------------------------------------------------------


def read(task: Task, tool: str, arguments: dict[str, JsonValue]) -> ReadResult:
    """Run one read for the task inside its audience boundary, recording which
    statements it put in front of the agent."""
    from .. import drafts_store

    state = WritingState.model_validate(task.state)
    if state.pending is not None:
        raise ValueError("this task's document is being reviewed")
    ctx = _resume(state)
    result = loop._dispatch_read(tool, arguments, ctx)
    _keep_reads(state, ctx)
    agent_tasks.save(drafts_store.connection(), task.id, state=_dump(state))
    return result


# --- submitting ----------------------------------------------------------------


def submit(task: Task, claimant: str, result: dict[str, JsonValue]) -> Submitted:
    """Gate one emitted document as the loop's emit gate does, then review it."""
    state = WritingState.model_validate(task.state)
    if state.pending is not None:
        raise ValueError("this task's document is being reviewed")
    try:
        ctx = _resume(state)
    except ValueError as exc:
        return _give_up(task, state, str(exc))
    try:
        title, body, ids, gaps = parse_emit_input(dict(result))
        definitions = parse_emit_flows(dict(result))
    except ValueError as exc:
        state.malformed += 1
        if state.malformed > loop._MAX_MALFORMED_RETRIES:
            return _close(
                task,
                state,
                loop._nothing(ctx, f"the emitted document was malformed: {exc}"),
            )
        return _refused(
            task,
            state,
            [Finding(check="shape", problem=str(exc))],
            loop._MAX_MALFORMED_RETRIES - state.malformed + 1,
        )
    problem, flows = loop._submission_problem(ctx, title, body, ids, definitions)
    if problem is not None:
        state.emit_blocks += 1
        if state.emit_blocks > loop._MAX_EMIT_BLOCKS:
            return _close(
                task,
                state,
                loop._nothing(ctx, f"the document was not recorded: {problem}"),
            )
        return _refused(
            task,
            state,
            [Finding(check="grounding", problem=problem)],
            loop._MAX_EMIT_BLOCKS - state.emit_blocks + 1,
            returned=_Returned(title, body, definitions, flows, ids),
        )
    links, unmatched = loop._resolve_links(ctx, body)
    pending = Pending(
        title=title,
        body=body,
        statement_ids=loop._with_flow_statements(ids, flows),
        gaps=gaps,
        concept_links=links,
        flows=flows,
        unmatched_links=unmatched,
    )
    if state.request.review == "agent":
        return _queue_review(task, claimant, state, ctx, pending)
    return _server_review(task, state, ctx, pending)


def _server_review(
    task: Task, state: WritingState, ctx: loop._RunContext, pending: Pending
) -> Submitted:
    with (
        admission.model_loop_slot(),
        ai.usage.attributed("docgen", run_id=state.request.run_id),
    ):
        record = loop._review(
            ctx, pending.title, pending.body, pending.statement_ids, pending.flows
        )
    if record is None:
        return _close(
            task,
            state,
            loop._nothing(
                ctx, f"the document could not be reviewed: {ctx.review_error}"
            ),
        )
    return _reviewed(task, state, ctx, pending, record, ctx.cited_statements)


def _reviewed(
    task: Task,
    state: WritingState,
    ctx: loop._RunContext,
    pending: Pending,
    record: ReviewRecord,
    cited: dict[str, str] | None,
) -> Submitted:
    """Keep a passed document; send a refused one back while a retry is
    left, as the loop gives its writer one fresh attempt."""
    record = record.model_copy(update={"attempts": state.reviews + 1})
    if record.passed:
        ctx.cited_statements = cited
        if not ctx.trace.unmatched_links:
            loop.note_unmatched_links(ctx, pending.unmatched_links)
        written = DocumentWritten(
            slug=loop._slug(pending.title),
            title=pending.title,
            body=pending.body,
            statement_ids=pending.statement_ids,
            cited_statements=cited,
            concept_links=pending.concept_links,
            flows=pending.flows,
            guideline_set=state.request.guideline_set,
            document_type=state.request.document_type,
            review=record,
            gaps=loop._merged_gaps(ctx, pending.gaps),
            trace=loop._build_trace(
                ctx, "document_written", cited=pending.statement_ids
            ),
        )
        return _close(
            task,
            state,
            written,
            note=_links_note(pending.unmatched_links),
        )
    state.reviews += 1
    state.pending = None
    if state.reviews <= loop._MAX_REVIEW_RETRIES:
        return _refused(
            task,
            state,
            _review_findings(record),
            loop._MAX_REVIEW_RETRIES - state.reviews + 1,
            returned=_Returned(
                pending.title,
                pending.body,
                pending.flows,
                pending.flows,
                pending.statement_ids,
            ),
        )
    refused = loop._nothing(
        ctx,
        loop._review_refusal_reason(record),
        review=record,
        title=pending.title,
        body=pending.body,
        cited=pending.statement_ids,
        links=pending.concept_links,
        flows=pending.flows,
    )
    return _close(task, state, refused)


def _review_findings(record: ReviewRecord) -> list[Finding]:
    checks: Sequence[tuple[Literal["exposure", "conformance"], ReviewCheck]] = (
        ("exposure", record.exposure),
        ("conformance", record.conformance),
    )
    return [
        Finding(check=name, where=finding.where, problem=finding.problem)
        for name, check in checks
        if check.status == "fail"
        for finding in check.findings
    ]


@dataclasses.dataclass(frozen=True)
class _Returned:
    """A submission that was read and then refused."""

    title: str
    body: str
    definitions: Sequence[FlowDefinition]
    #: Those of `definitions` the server drew.
    drawn: Sequence[StoredFlow]
    statement_ids: Sequence[str]


def _refused(
    task: Task,
    state: WritingState,
    findings: list[Finding],
    retries_left: int,
    *,
    returned: _Returned | None = None,
) -> Submitted:
    """Refuse a submission. One that could be read goes into the brief with
    its findings: the task may be taken up again without the conversation
    that wrote it, by this agent or another."""
    from .. import drafts_store

    conn = drafts_store.connection()
    if returned is not None and task.brief is not None:
        state.opening_input = state.opening_input or str(task.brief["input"])
        agent_tasks.save(
            conn,
            task.id,
            brief={
                **task.brief,
                "input": state.opening_input
                + "\n\n"
                + prompts.returned_submission(
                    title=returned.title,
                    body=returned.body,
                    definitions=returned.definitions,
                    drawn=returned.drawn,
                    statement_ids=returned.statement_ids,
                    findings=[
                        f"{finding.check}: "
                        + (f"{finding.where} — " if finding.where else "")
                        + finding.problem
                        for finding in findings
                    ],
                ),
            },
        )
    return agent_tasks.refused(conn, task, findings, retries_left, state=_dump(state))


def _links_note(unmatched: Sequence[str]) -> str:
    if not unmatched:
        return ""
    return (
        " The document holds "
        + loop.unmatched_links_note(unmatched)
        + ". Revise the document to correct them."
    )


def _close(
    task: Task,
    state: WritingState,
    result: DocgenResult,
    *,
    note: str = "",
) -> Submitted:
    """Record the run's outcome as an internal run's is recorded, and close
    the task."""
    from .. import doc_runs, drafts_store

    request = state.request
    conn = drafts_store.connection()
    outcome = doc_runs.record_result(
        conn,
        request.run_id,
        result,
        guideline_set=request.guideline_set,
        document_type=request.document_type,
        revision_target=request.target,
        anchor_entity_id=request.anchor_entity_id,
    )
    if outcome == "failed":
        return agent_tasks.closed(
            conn,
            task,
            "Could not save the document. See get_documentation_run for details.",
            failed=True,
        )
    if isinstance(result, NothingWritten):
        return agent_tasks.closed(
            conn,
            task,
            result.reason,
            failed=True,
            findings=_review_findings(result.review) if result.review else [],
        )
    return agent_tasks.closed(
        conn,
        task,
        "The document was reviewed and saved; see get_documentation_run." + note,
    )


# --- agent review --------------------------------------------------------------


def _queue_review(
    task: Task,
    claimant: str,
    state: WritingState,
    ctx: loop._RunContext,
    pending: Pending,
) -> Submitted:
    """Hold the grounded document for a review by an agent other than its
    writer, briefed as the server's reviewer would be."""
    from .. import drafts_store

    conn = drafts_store.connection()
    request = state.request
    statements = ctx.substrate.call("get_statements", {"ids": pending.statement_ids})
    check_exposure = bool((ctx.exposure or "").strip()) or ctx.audience is not None
    assert ctx.guideline_set is not None and ctx.document_type is not None
    tool = review_tool_def(check_exposure=check_exposure)
    brief = _json.validate_python(
        {
            "protocol": agent_tasks.PROTOCOL,
            "instructions": prompts.build_review_system_prompt(
                instructions=ctx.review_instructions,
                guideline_set=ctx.guideline_set,
                document_type=ctx.document_type,
                exposure=ctx.exposure,
                template=ctx.template,
                audience=ctx.audience,
                locale=ctx.locale,
            ),
            "input": prompts.review_message(
                prompt=ctx.prompt,
                title=pending.title,
                body=pending.body,
                statements=statements,
                placed_media=loop._placed(ctx, pending.body),
                placed_flows=pending.flows,
            ),
            "read_tools": [],
            "result": tool["description"],
            "result_schema": tool["input_schema"],
            **request.language_fields(ctx),
            "profile": _profile(ctx),
            "writer_task": task.id,
        }
    )
    with store.transaction(conn):
        conn.execute("BEGIN IMMEDIATE")
        agent_tasks.held(conn, task.id, claimant)
        agent_tasks.create(
            conn,
            "document_review",
            subject_id=state.request.run_id,
            brief=brief,
            state=_dump(
                ReviewState(
                    writer_task=task.id,
                    check_exposure=check_exposure,
                    cited_statements=loop._statement_texts(statements),
                )
            ),
        )
    state.pending = pending
    agent_tasks.save(
        conn, task.id, state=_dump(state), findings=[], submitted_by=claimant
    )
    agent_tasks.set_status(conn, task.id, "in_review")
    return Submitted(
        task_id=task.id,
        status="in_review",
        message="Grounded. An agent reviews the document next; a refused "
        "review returns the task to the queue with its findings."
        + _links_note(pending.unmatched_links),
    )


def submit_review(
    task: Task, _claimant: str, result: dict[str, JsonValue]
) -> Submitted:
    """Take an agent's review of a held document, as the loop takes its
    reviewer's `record_review`."""
    from .. import drafts_store

    conn = drafts_store.connection()
    review = ReviewState.model_validate(task.state)
    writer = agent_tasks.get(conn, review.writer_task)
    if writer is None or writer.finished_at is not None:
        agent_tasks.finish(conn, task.id, "failed", error="the document is gone")
        raise ValueError("the document this review was for is no longer waiting")
    state = WritingState.model_validate(writer.state)
    pending = state.pending
    assert pending is not None
    try:
        ctx = _resume(state)
    except ValueError as exc:
        agent_tasks.finish(conn, task.id, "failed", error=str(exc))
        return _give_up(writer, state, str(exc)).model_copy(update={"task_id": task.id})
    try:
        exposure, conformance = parse_review_input(
            dict(result), check_exposure=review.check_exposure
        )
    except (TypeError, ValueError) as exc:
        review.malformed += 1
        if review.malformed > loop._MAX_MALFORMED_RETRIES:
            agent_tasks.finish(conn, task.id, "failed", error=str(exc))
            outcome = _close(
                writer,
                state,
                loop._nothing(
                    ctx,
                    f"the document could not be reviewed: the review was malformed: {exc}",
                ),
            )
            return outcome.model_copy(update={"task_id": task.id})
        return agent_tasks.refused(
            conn,
            task,
            [Finding(check="shape", problem=str(exc))],
            loop._MAX_MALFORMED_RETRIES - review.malformed + 1,
            state=_dump(review),
        )
    record = ReviewRecord(
        exposure=exposure,
        conformance=conformance,
        attempts=state.reviews + 1,
        passed=exposure.status in ("pass", "unchecked")
        and conformance.status == "pass",
    )
    ctx.review = record
    ctx.trace.reviews.append(
        {
            "attempt": record.attempts,
            "exposure": exposure.model_dump(),
            "conformance": conformance.model_dump(),
            "passed": record.passed,
            "reviewer": "agent",
        }
    )
    agent_tasks.finish(conn, task.id, "done")
    outcome = _reviewed(writer, state, ctx, pending, record, review.cited_statements)
    if outcome.status == "refused":
        agent_tasks.set_status(conn, writer.id, "waiting")
        message = "Review recorded: the document goes back to its writer's queue."
    elif outcome.status == "accepted":
        message = "Review recorded: the document was saved."
    else:
        message = "Review recorded: " + outcome.message
    return Submitted(
        task_id=task.id,
        status="accepted",
        message=message,
        findings=outcome.findings,
    )


def _give_up(task: Task, state: WritingState, reason: str) -> Submitted:
    """Record the run as having written nothing for `reason`, keeping a
    document still held for review so a person can judge it."""
    request = state.request
    pending = state.pending
    return _close(
        task,
        state,
        NothingWritten(
            reason=reason,
            guideline_set=request.guideline_set,
            document_type=request.document_type,
            title=None if pending is None else pending.title,
            body=None if pending is None else pending.body,
            concept_links=[] if pending is None else pending.concept_links,
            flows=[] if pending is None else pending.flows,
        ),
    )


def give_up(task: Task, reason: str) -> None:
    _give_up(task, WritingState.model_validate(task.state), reason)


def give_up_review(task: Task, reason: str) -> None:
    from .. import drafts_store

    review = ReviewState.model_validate(task.state)
    writer = agent_tasks.get(drafts_store.connection(), review.writer_task)
    if writer is None or writer.finished_at is not None:
        return
    _give_up(
        writer,
        WritingState.model_validate(writer.state),
        f"the document could not be reviewed: {reason}",
    )


WRITING = agent_tasks.Handler(
    prepare=prepare, read=read, submit=submit, give_up=give_up
)
REVIEW = agent_tasks.Handler(submit=submit_review, give_up=give_up_review)
