"""Thread-per-run documentation executor.

A generation run is one long agent loop rather than a drainable queue, so each
run gets one daemon thread; the concurrency bound is counted from the database
and therefore survives a restart. External agents record results directly.

A run admitted while the bound is full waits, unstarted, in `_waiting` and
starts in admission order as running ones finish. The wait lives in this
process, so at startup `resume_after_restart` admits every unfinished run again
in its original order. A running run starts from scratch, which is safe because
its only lasting effect is its final document write; a run that had already
written its document is finished as written.

The generation loop hands back the DOCUMENT — slug, title, body — and this
module persists it. That puts the write where the run id and the connection
already are, so `last_run_id` needs no extra plumbing to be correct.

Which document a run writes is decided here, before the run starts, and never
by the model. A revision names its document; a request naming an anchor entity
revises the document holding that identity, if one exists. A request without
either creates a document.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Literal

from . import (
    admission,
    ai,
    ai_prompts,
    docgen,
    docs_store,
    locales,
    model_settings,
    product_settings,
    prompt_store,
    request_timing,
    workers,
)
from .ai import Provider
from .docgen.config import DocgenConfig
from .docgen.schema import (
    STORED_FLOWS,
    CurrentDocument,
    DocgenResult,
    DocumentWritten,
    ExistingDocument,
    RefusedDraft,
    ReviewCheck,
    ReviewRecord,
    RevisionTarget,
    TranslationSource,
    revision_flows,
)
from .docgen.trace import ReviewNote, RunSummary

if TYPE_CHECKING:
    from .documentation_profiles import CatalogueSnapshot


logger = logging.getLogger(__name__)
QUARANTINE_RESTART_ERROR = (
    "Interrupted by a server restart; this server runs in quarantine, so it was "
    "not started again. Retry starts it again."
)
_spawn_lock = threading.Lock()
runs = workers.Runs("docgen")
_waiting: dict[str, Callable[[sqlite3.Connection], None]] = {}


def start_run(
    *,
    prompt: str,
    guideline_set: str | None,
    document_type: str | None,
    created_by: str | None,
    conn: sqlite3.Connection,
    provider: Provider | Literal["agent"] | None = None,
    target_document_id: str | None = None,
    expected_revision: int | None = None,
    anchor_entity_id: str | None = None,
    locale: str | None = None,
    source_document_id: str | None = None,
    source_revision: int | None = None,
    review_notes: Sequence[ReviewNote] = (),
    restart_run_id: str | None = None,
    retry_of: str | None = None,
    attempt: int = 0,
    request: docs_store.RunRequest | None = None,
) -> str:
    """Admit a run, deciding first which document it writes.

    `review_notes` brief the writer, and only the writer, with what an earlier
    review found; with `retry_of`, the document that run submitted goes with
    them, so the writer revises it.
    `restart_run_id` re-admits an unfinished run without changing its identity.

    `provider="agent"`, or no provider while documentation is set to External
    agent, queues the run for an outside agent (`docgen.external`) instead
    of starting a worker.
    """
    selection = model_settings.get("docgen")
    agent = provider == "agent" or (
        selection.external_agent
        and (provider is None or retry_of is not None or restart_run_id is not None)
    )
    review = selection.agent_review if agent else "server"
    config = DocgenConfig.from_env(
        provider=None if provider == "agent" else provider, selection=selection
    )
    if not agent:
        instructions = ai_prompts.resolve("docgen", default_path=config.doctrine_path)
        review_instructions = ai_prompts.resolve("document_review")
    if review == "server":
        if not config.model:
            raise ValueError(model_settings.missing_model("docgen", config.provider))
        if reason := model_settings.provider_availability(config.provider).reason:
            raise ValueError(reason)
    max_active = _max_active()
    from . import documentation_profiles

    profiles = (
        documentation_profiles.capture() if prompt_store.is_configured() else None
    )
    source = docs_store.translation_source(
        conn, source_document_id, source_revision, target_document_id
    )
    guideline_set, document_type, locale, target = _resolve_document(
        conn,
        profiles,
        agent=agent,
        guideline_set=guideline_set,
        document_type=document_type,
        anchor_entity_id=anchor_entity_id,
        locale=locale,
        source=source,
        target_document_id=target_document_id,
        expected_revision=expected_revision,
    )
    refused_draft = _refused_draft(conn, retry_of) if review_notes else None
    writer_anchor = anchor_entity_id
    if target is not None:
        writer_anchor = _document_anchor(conn, target.document.id)
    elif source is not None:
        writer_anchor = source["anchor_entity_id"]
    translation = _translation(source) if source is not None else None

    with _spawn_lock:
        if restart_run_id is None:
            if existing := docs_store.prior_run(conn, request, retry_of):
                return existing
            run_id = docs_store.create_run(
                conn,
                request=request,
                locale=locale,
                source_document_id=source_document_id,
                source_revision=source_revision,
                prompt=prompt,
                guideline_set=guideline_set,
                document_type=document_type,
                created_by=created_by,
                provider="agent" if agent else config.provider,
                model=config.model if review == "server" else None,
                reasoning_effort=config.reasoning_effort
                if review == "server"
                else None,
                target_document_id=None if target is None else target.document.id,
                target_revision=None if target is None else target.revision,
                anchor_entity_id=anchor_entity_id,
                review_notes=review_notes,
                retry_of=retry_of,
                attempt=attempt,
            )
        else:
            run_id = restart_run_id
            docs_store.readmit_run(
                conn,
                run_id,
                guideline_set=guideline_set,
                document_type=document_type,
                provider="agent" if agent else config.provider,
                model=config.model if review == "server" else None,
                reasoning_effort=config.reasoning_effort
                if review == "server"
                else None,
                target_document_id=None if target is None else target.document.id,
                target_revision=None if target is None else target.revision,
            )

        def launch(conn: sqlite3.Connection) -> None:
            _launch(
                conn,
                run_id,
                prompt,
                locale,
                translation,
                guideline_set,
                document_type,
                config,
                target,
                profiles,
                instructions,
                review_instructions,
                anchor_entity_id,
                writer_anchor,
                review_notes,
                refused_draft,
            )

        try:
            if profiles is not None and guideline_set and document_type:
                _record_profile(conn, run_id, profiles, guideline_set, document_type)
            if agent:
                from .docgen import external

                assert guideline_set is not None and document_type is not None
                external.queue(
                    conn,
                    external.Request(
                        run_id=run_id,
                        prompt=prompt,
                        locale=locale,
                        translation=translation,
                        guideline_set=guideline_set,
                        document_type=document_type,
                        anchor_entity_id=anchor_entity_id,
                        writer_anchor=writer_anchor,
                        target=target,
                        review_notes=list(review_notes),
                        refused_draft=refused_draft,
                        review=review,
                        provider=config.provider,
                        model=config.model,
                        reasoning_effort=config.reasoning_effort,
                    ),
                )
            elif _waiting or docs_store.count_active(conn) >= max_active:
                _waiting[run_id] = launch
            else:
                launch(conn)
        except Exception as exc:
            _fail_start(conn, run_id, exc)
            raise
        return run_id


def resume_after_restart(conn: sqlite3.Connection) -> tuple[int, int]:
    """Admit again, under their own ids and in admission order, the runs a
    previous process left unfinished. Returns (re-admitted, failed); a run
    that had already written its document is finished as written and counts
    as neither."""
    readmitted = 0
    failed = 0
    retries = product_settings.get(product_settings.DocgenSettings).restart_retries
    for row in docs_store.reset_unfinished(conn):
        run_id = str(row["id"])
        if (document_id := docs_store.document_written_by(conn, run_id)) is not None:
            docs_store.finish_run(
                conn, run_id, outcome="document_written", document_id=document_id
            )
            continue
        if (restarts := int(row["restarts"])) > retries:
            docs_store.finish_run(
                conn,
                run_id,
                outcome="failed",
                error=f"Interrupted by {restarts} server "
                f"restart{'s' if restarts != 1 else ''} and not started again. "
                "Retry starts it again.",
            )
            failed += 1
            continue
        try:
            anchored = row["anchor_entity_id"] is not None
            review_notes: Sequence[ReviewNote] = (
                json.loads(str(row["review_notes"])) if row["review_notes"] else ()
            )
            start_run(
                restart_run_id=run_id,
                locale=row["locale"],
                source_document_id=row["source_document_id"],
                source_revision=row["source_revision"],
                conn=conn,
                prompt=str(row["prompt"]),
                guideline_set=row["guideline_set"],
                document_type=row["document_type"],
                created_by=row["created_by"],
                provider=row["provider"],
                anchor_entity_id=row["anchor_entity_id"],
                target_document_id=None if anchored else row["target_document_id"],
                expected_revision=None if anchored else row["target_revision"],
                review_notes=review_notes,
                retry_of=row["retry_of"],
            )
            readmitted += 1
        except Exception as exc:  # noqa: BLE001 — each invalid run is isolated
            error = (
                "Interrupted by a server restart and not started again: "
                f"{str(exc).rstrip('.')}. Retry starts it again."
            )
            docs_store.finish_run(conn, run_id, outcome="failed", error=error)
            failed += 1
            logger.warning("documentation run %s was not restarted: %s", run_id, exc)
    return readmitted, failed


def _resolve_document(
    conn: sqlite3.Connection,
    profiles: CatalogueSnapshot | None,
    *,
    agent: bool,
    guideline_set: str | None,
    document_type: str | None,
    anchor_entity_id: str | None,
    locale: str | None,
    source: sqlite3.Row | None,
    target_document_id: str | None,
    expected_revision: int | None,
) -> tuple[str | None, str | None, str | None, RevisionTarget | None]:
    if locale is not None:
        locale = locales.normalize(locale)
    if source is not None and target_document_id is None:
        if anchor_entity_id is not None:
            raise ValueError("A translation inherits its concept. Omit the anchor.")
        guideline_set, document_type = docs_store.translation_pair(
            conn, source, guideline_set, document_type, locale
        )
    default_locale = (
        profiles.locale(guideline_set) if profiles and guideline_set else None
    )
    target = _target(
        conn,
        target_document_id,
        expected_revision,
        anchor_entity_id=anchor_entity_id,
        guideline_set=guideline_set,
        document_type=document_type,
        locale=locale or default_locale,
    )
    if target is not None:
        guideline_set = target.document.guideline_set
        document_type = target.document.document_type
        if locale and target.document.locale and locale != target.document.locale:
            raise ValueError(
                "Revisions keep their locale. Request a translation instead."
            )
        locale = locale or target.document.locale
    if agent:
        guideline_set, document_type = _agent_pair(
            profiles, guideline_set, document_type
        )
    if not locale and profiles and guideline_set:
        locale = profiles.locale(guideline_set)
    return guideline_set, document_type, locale, target


def _translation(source: sqlite3.Row) -> TranslationSource:
    from . import media

    return TranslationSource(
        document_id=source["document_id"],
        revision=source["revision"],
        title=source["title"],
        body=media.IMAGE.sub(r"[Image: \1]", source["body"]),
        statement_ids=tuple(json.loads(source["statement_ids"])),
        audience_id=source["audience_id"],
    )


def _refused_draft(conn: sqlite3.Connection, run_id: str | None) -> RefusedDraft | None:
    """The document a refused run submitted, for the run that retries it."""
    row = None if run_id is None else docs_store.get_run(conn, run_id)
    if row is None or not row["draft_title"] or not row["draft_body"]:
        return None
    return RefusedDraft(
        title=str(row["draft_title"]),
        body=str(row["draft_body"]),
        flows=tuple(STORED_FLOWS.validate_json(row["draft_flows"] or "[]")),
    )


def _agent_pair(
    profiles: CatalogueSnapshot | None,
    guideline_set: str | None,
    document_type: str | None,
) -> tuple[str, str]:
    """The template an agent's run writes against. An internal run may let
    its model choose; an agent is briefed with one template, so the request
    must leave only one."""
    from . import guidelines
    from .docgen import loop as docgen_loop

    catalogue = (
        profiles.catalogue()
        if profiles is not None
        else guidelines.catalogue(prompt_store.connection())
    )
    if guideline_set is not None and guideline_set not in catalogue:
        raise ValueError(f"unknown guideline set '{guideline_set}'")
    pairs = [
        (name, kind)
        for name, kinds in docgen_loop._narrow(
            catalogue, guideline_set, document_type
        ).items()
        for kind in kinds
    ]
    if len(pairs) != 1:
        raise ValueError(
            "An external agent writes against one template: choose the "
            "guideline set and document type."
        )
    return pairs[0]


def _db_path(conn: sqlite3.Connection) -> str:
    rows = conn.execute("PRAGMA database_list").fetchall()
    main = next((row for row in rows if row["name"] == "main"), None)
    return main["file"] if main is not None else ""


def _max_active() -> int:
    return product_settings.get(product_settings.ConcurrencySettings).documentation_runs


def _start_waiting(conn: sqlite3.Connection) -> None:
    """Start waiting runs, oldest first, while the bound has room. `conn` is
    the finishing worker's: the admitting caller's may belong to its thread."""
    with _spawn_lock:
        while _waiting:
            run_id, launch = next(iter(_waiting.items()))
            if docs_store.count_active(conn) >= _max_active():
                return
            del _waiting[run_id]
            try:
                launch(conn)
            except Exception as exc:  # noqa: BLE001 — the run records why
                _fail_start(conn, run_id, exc)


def _launch(
    conn: sqlite3.Connection,
    run_id: str,
    prompt: str,
    locale: str | None,
    translation: TranslationSource | None,
    guideline_set: str | None,
    document_type: str | None,
    config: DocgenConfig,
    target: RevisionTarget | None,
    profiles: CatalogueSnapshot | None,
    instructions: ai_prompts.Snapshot,
    review_instructions: ai_prompts.Snapshot,
    anchor_entity_id: str | None,
    writer_anchor: str | None,
    review_notes: Sequence[ReviewNote],
    refused_draft: RefusedDraft | None,
) -> None:
    """Count the run against the bound and start its worker. Called with
    `_spawn_lock` held."""
    docs_store.mark_started(conn, run_id)
    db_path = _db_path(conn)

    @request_timing.tracked("background documentation run")
    def run() -> None:
        ai.usage.attribute(run_id=run_id)
        # An in-memory database can only be reached on its original connection.
        worker = None
        try:
            try:
                worker = docs_store.connect(db_path) if db_path else conn

                def progress(update: RunSummary) -> None:
                    assert worker is not None
                    docs_store.record_progress(worker, run_id, update)

                with admission.model_loop_slot():
                    result = docgen.run_docgen(
                        prompt,
                        guideline_set=guideline_set,
                        document_type=document_type,
                        config=config,
                        revision_target=target,
                        locale=locale,
                        translation=translation,
                        profiles=profiles,
                        instructions=instructions,
                        review_instructions=review_instructions,
                        anchor_entity_id=writer_anchor,
                        run_id=run_id,
                        on_progress=progress,
                        review_notes=review_notes,
                        refused_draft=refused_draft,
                    )
            except Exception as exc:
                logger.exception("documentation run failed: %s", run_id)
                if worker is None:
                    # Retry a failed connection once to release the run's slot.
                    worker = docs_store.connect(db_path)
                docs_store.finish_run(
                    worker,
                    run_id,
                    outcome="failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            else:
                record_result(
                    worker,
                    run_id,
                    result,
                    guideline_set=guideline_set,
                    document_type=document_type,
                    revision_target=target,
                    anchor_entity_id=anchor_entity_id,
                    profiles=profiles,
                )
            _start_waiting(worker)
        except Exception:
            logger.exception("could not finalize documentation run %s", run_id)
        finally:
            if worker is not None and db_path:
                worker.close()

    runs.spawn(run_id, run)


def _fail_start(conn: sqlite3.Connection, run_id: str, exc: Exception) -> None:
    """A run that never got its worker must not stay unfinished."""
    try:
        docs_store.finish_run(
            conn,
            run_id,
            outcome="failed",
            error=f"failed to start: {type(exc).__name__}: {exc}",
        )
    except Exception:  # noqa: BLE001 — startup restart sweep is the backstop
        logger.exception("could not finalize failed start of %s", run_id)


def _target(
    conn: sqlite3.Connection,
    document_id: str | None,
    expected_revision: int | None,
    *,
    anchor_entity_id: str | None,
    guideline_set: str | None,
    document_type: str | None,
    locale: str | None,
) -> RevisionTarget | None:
    """The document a run revises, or None when it creates one."""
    if anchor_entity_id is not None:
        if document_id is not None:
            raise ValueError("A revision already names its document; omit the anchor.")
        anchored = _anchored_document(
            conn, anchor_entity_id, guideline_set, document_type, locale
        )
        if anchored is not None:
            document_id, expected_revision = anchored
    if document_id is None:
        if expected_revision is not None:
            raise ValueError("expected_revision requires a target document")
        return None
    if expected_revision is None:
        raise ValueError("expected_revision is required to revise a document")
    return _revision_target(conn, document_id, expected_revision)


def _document_anchor(conn: sqlite3.Connection, document_id: str) -> str | None:
    row = docs_store.get_document(conn, document_id)
    return None if row is None else row["anchor_entity_id"]


def _anchored_document(
    conn: sqlite3.Connection,
    anchor_entity_id: str,
    guideline_set: str | None,
    document_type: str | None,
    locale: str | None,
) -> tuple[str, int] | None:
    """The document and head revision an anchored request revises, if one exists."""
    if not guideline_set or not document_type:
        raise ValueError(
            "An anchor entity needs guideline_set and document_type: together "
            "they identify the document."
        )
    anchored = docs_store.find_by_anchor(
        conn, guideline_set, document_type, anchor_entity_id, locale
    )
    if anchored is None:
        docs_store.require_free_anchor(
            conn, guideline_set, document_type, anchor_entity_id
        )
        return None
    return str(anchored["id"]), int(anchored["current_revision"])


def _revision_target(
    conn: sqlite3.Connection, document_id: str, expected_revision: int
) -> RevisionTarget:
    """Pin the version a revision replaces and the text it starts from."""
    row = docs_store.require_revision(conn, document_id, expected_revision)
    stored = docs_store.get_revision(conn, document_id, expected_revision)
    return RevisionTarget(
        document=ExistingDocument(
            id=document_id,
            slug=str(row["slug"]),
            title=str(row["title"]),
            guideline_set=str(row["guideline_set"]),
            document_type=str(row["document_type"]),
            body_digest=docs_store.body_digest(str(row["body"])),
            locale=row["locale"],
        ),
        revision=expected_revision,
        current=CurrentDocument(
            body=str(row["body"]),
            flows=() if stored is None else tuple(revision_flows(stored)),
            statement_ids=()
            if stored is None
            else tuple(json.loads(stored["statement_ids"])),
        ),
    )


def _record_profile(
    conn: sqlite3.Connection,
    run_id: str,
    profiles: CatalogueSnapshot,
    set_name: str,
    document_type: str,
) -> None:
    from dataclasses import asdict

    references = {
        name: asdict(ref)
        for name, ref in profiles.references(set_name, document_type).items()
    }
    texts = dict(
        zip(
            ("guidance", "exposure", "template"),
            profiles.texts(set_name, document_type),
            strict=True,
        )
    )
    audience = profiles.audience(set_name)
    conn.execute(
        "UPDATE documentation_runs SET profile_revisions = ?, profile_snapshot = ?, locale = coalesce(locale, ?) WHERE id = ?",
        (
            json.dumps(references),
            json.dumps(
                {
                    "guideline_set": set_name,
                    "document_type": document_type,
                    "texts": texts,
                    "locale": profiles.locale(set_name),
                    "references": references,
                    "audience": asdict(audience) if audience is not None else None,
                }
            ),
            profiles.locale(set_name),
            run_id,
        ),
    )
    conn.commit()


def _review_notes(record: ReviewRecord | None) -> list[ReviewNote]:
    """The failed checks' findings of a review the runner reported."""
    if record is None:
        return []
    checks: list[tuple[Literal["exposure", "conformance"], ReviewCheck]] = [
        ("exposure", record.exposure),
        ("conformance", record.conformance),
    ]
    return [
        ReviewNote(check=name, where=finding.where, problem=finding.problem)
        for name, check in checks
        if check.status == "fail"
        for finding in check.findings
    ]


def record_result(
    conn: sqlite3.Connection,
    run_id: str,
    result: DocgenResult,
    *,
    guideline_set: str | None,
    document_type: str | None,
    revision_target: RevisionTarget | None,
    anchor_entity_id: str | None,
    profiles: CatalogueSnapshot | None = None,
) -> Literal["document_written", "nothing_written", "failed"]:
    """Record the writer's result and report the outcome that actually landed."""
    target = revision_target.document if revision_target else None
    document_id = None
    error = None
    outcome: Literal["document_written", "nothing_written", "failed"]
    summary = result.trace.get("summary")
    if not isinstance(summary, dict):
        summary = None
    try:
        requested = (guideline_set, document_type)
        # A revision or an anchored request already has a fixed identity.
        if target is None and anchor_entity_id is None:
            guideline_set = result.guideline_set or guideline_set
            document_type = result.document_type or document_type
        docs_store.mark_started(
            conn, run_id, guideline_set=guideline_set, document_type=document_type
        )
        if (
            profiles is not None
            and guideline_set
            and document_type
            and (guideline_set, document_type) != requested
        ):
            _record_profile(conn, run_id, profiles, guideline_set, document_type)

        if isinstance(result, DocumentWritten):
            if not result.statement_ids:
                raise ValueError("a document that rests on nothing is not recorded")
            run = docs_store.get_run(conn, run_id)
            assert run is not None
            document_id = docs_store.upsert_document(
                conn,
                locale=run["locale"],
                source_document_id=run["source_document_id"],
                source_revision=run["source_revision"],
                slug=target.slug if target else result.slug,
                title=result.title,
                body=result.body,
                guideline_set=guideline_set,
                document_type=document_type,
                statement_ids=result.statement_ids,
                cited_statements=result.cited_statements,
                concept_links=[link.model_dump() for link in result.concept_links],
                flows=[flow.model_dump() for flow in result.flows],
                review=result.review.model_dump(),
                run_id=run_id,
                updates=target.id if target else None,
                expected_revision=revision_target.revision if revision_target else None,
                replacing=target.body_digest if target else None,
                anchor_entity_id=anchor_entity_id if target is None else None,
            )
        else:
            error = result.reason
            if summary is not None and (notes := _review_notes(result.review)):
                summary = {**summary, "review_findings": notes}
        outcome = result.outcome
    except Exception as exc:
        logger.exception("documentation run failed: %s", run_id)
        outcome = "failed"
        error = f"{type(exc).__name__}: {exc}"

    # Preserve a refused or conflicting draft for inspection and retry.
    keep = document_id is None and result.body is not None
    docs_store.finish_run(
        conn,
        run_id,
        outcome=outcome,
        document_id=document_id,
        error=error,
        draft_title=result.title if document_id is None else None,
        draft_body=result.body if keep else None,
        draft_concept_links=[link.model_dump() for link in result.concept_links]
        if keep
        else None,
        draft_flows=[flow.model_dump() for flow in result.flows] if keep else None,
        matched_document_id=target.id if target else None,
        summary=summary,
    )
    return outcome
