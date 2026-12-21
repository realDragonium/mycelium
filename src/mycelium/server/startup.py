"""Process startup: opening every database and loading the vector indexes.

`init` is the one place the runtime context is built, and stdio and HTTP both
call it. It builds the context whole or not at all: on re-entry it clears the
old context first, so a failure partway leaves the process uninitialized
rather than serving stale indexes against a new substrate. An index file that
is missing or marked dirty is rebuilt by re-embedding before the context
exists.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .. import databases, quarantine, runtime, store
from ..app_context import AppContext
from ..layout_baker import LayoutBaker
from ..runtime import auth_db, db, drafts_db, prompts_db
from .draft_application import substrate_application_result
from .indexes import (
    NAME_INDEX,
    STATEMENT_INDEX,
    load_or_rebuild,
    prune_stranded_name_vectors,
)
from .prompt_texts import seed_prompt_texts

logger = logging.getLogger(__name__)
index_logger = logging.getLogger("mycelium.server.indexes")

Phase = Literal["starting", "migrating", "indexing", "ready", "failed"]

# Each of these stopped one worker. A start that still sets one is refused
# rather than run with that worker on.
_RETIRED_SWITCHES = (
    "MYCELIUM_DISABLE_MENTION_WORKER",
    "MYCELIUM_DISABLE_EMBED_WORKER",
    "MYCELIUM_DISABLE_AUDIENCE_WORKER",
    "MYCELIUM_DISABLE_CURATION_WORKER",
    "MYCELIUM_DISABLE_REVIEW_SWEEP",
    "MYCELIUM_DISABLE_MAINTENANCE_WORKER",
    "MYCELIUM_DISABLE_LAYOUT_BAKE",
)


@dataclass(frozen=True)
class Startup:
    state: Phase
    #: The step under way, or why startup failed.
    detail: str
    started_at: float

    @property
    def elapsed_s(self) -> float:
        return round(time.monotonic() - self.started_at, 1)


#: None unless startup runs in the background (see `mark_starting`); a
#: synchronous start completes before anything could ask.
_startup: Startup | None = None

#: Loggers whose lines narrate a slow start: each one becomes the detail.
_PROGRESS_LOGGERS = ("mycelium.migrations", "mycelium.server.indexes")


def status() -> Startup | None:
    return _startup


def mark_starting() -> None:
    """Track a start that is about to run in the background, from before
    `init` begins on its thread."""
    global _startup
    _startup = Startup("starting", "", time.monotonic())


def _report(state: Phase, detail: str = "") -> None:
    global _startup
    if _startup is not None:
        _startup = Startup(state, detail, _startup.started_at)


class _Progress(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if _startup is not None:
            _report(_startup.state, record.getMessage())


def init(data_dir: Path) -> None:
    """Build the runtime context (see `_init`), reporting its progress through
    `status` so a caller can tell a slow start from a broken one."""
    started = time.monotonic()
    progress = _Progress(logging.INFO)
    loggers = [logging.getLogger(name) for name in _PROGRESS_LOGGERS]
    levels = [item.level for item in loggers]
    for item in loggers:
        item.addHandler(progress)
        if item.getEffectiveLevel() > logging.INFO:
            item.setLevel(logging.INFO)
    try:
        _init(data_dir)
    except BaseException as exc:
        _report("failed", str(exc) or type(exc).__name__)
        raise
    finally:
        for item, level in zip(loggers, levels, strict=True):
            item.removeHandler(progress)
            item.setLevel(level)
    _report("ready")
    logger.info("startup finished in %.1fs", time.monotonic() - started)


def _init(data_dir: Path) -> None:
    """Open the substrate + auth DBs and load (or create) the two
    vector indexes (statements, entity names).

    Auth lives in its own SQLite file (`mycelium-auth.db`) so the
    substrate file can be replaced without disturbing identity or
    tokens — drop `mycelium.db` and restart, every existing user
    session and bearer token keeps working.
    """
    # Invalidate before reconfiguring: if init is re-entered and fails partway
    # (store providers already repointed at the new data dir), leave the
    # process cleanly uninitialized rather than serving the old context's
    # indexes against the new substrate.
    runtime.ctx = None
    retired = [name for name in _RETIRED_SWITCHES if name in os.environ]
    if retired:
        raise RuntimeError(
            f"{', '.join(retired)} no longer exists. Unset it, and set "
            "MYCELIUM_DISABLE_BACKGROUND_WORK=1 to start without background work."
        )
    background_work = os.environ.get("MYCELIUM_DISABLE_BACKGROUND_WORK") != "1"

    from .. import ai_usage, auth_store, docs_store, drafts_store, prompt_store

    data_dir.mkdir(parents=True, exist_ok=True)
    _report("migrating", "Bringing the databases up to date")
    # Before any database is created or upgraded: a refused instance is left
    # exactly as it was found.
    databases.require_openable(data_dir)
    # Before anything below recreates a missing database empty.
    partial_restore = databases.check_restore(data_dir)
    store.configure_substrate(
        data_dir / "mycelium.db",
        history_path=data_dir / "mycelium-history.db",
    )
    baker = LayoutBaker(data_dir / "mycelium.db", enabled=background_work)
    # The substrate exists whole before any other database is written, so a
    # retry of an interrupted first start is admitted and never mistaken for
    # a data directory restored without it.
    store.migrate(db())
    prompt_store.configure(data_dir / "mycelium-prompts.db")
    prompts = prompts_db()
    prompt_store.migrate(prompts)
    prompt_store.initialize_settings(prompts)

    baker.ensure_initial()

    # Point each provider at its file and run the one-time migration on this
    # thread's connection; every other thread reopens lazily against the same
    # file (see the provider in each store module).
    auth_store.configure(data_dir / "mycelium-auth.db")
    auth_store.migrate(auth_db())

    drafts_store.configure(data_dir / "mycelium-drafts.db")
    drafts_store.migrate(drafts_db())
    from .. import media_bytes, media_store

    media_store.configure(data_dir / media_store.DB_NAME)
    media_store.migrate(media_store.connection())
    media_blobs = media_bytes.configured(data_dir)
    media_store.check_store(media_store.connection(), media_blobs, record=True)
    media_store.use_blobs(media_blobs)
    moved = media_store.move_legacy_bytes(media_store.connection(), media_blobs)
    if moved:
        logger.info("moved the bytes of %d media item(s) to the byte store", moved)
    ai_usage.install(data_dir / "mycelium-drafts.db")
    from .. import agent_tasks, draft_review_runs, draft_review_store

    docs_store.migrate(drafts_db())
    draft_review_store.mark_orphaned(
        drafts_db(),
        lambda application_id: substrate_application_result(application_id) is not None,
        agent_tasks.open_subjects(drafts_db()),
    )
    draft_review_runs.forget_backlog_job()
    from ..docgen import destinations

    destinations.bind_legacy_deliveries(drafts_db())

    seed_prompt_texts()

    from .. import doc_plans

    doc_plans.mark_orphaned(drafts_db())
    from .. import document_maintenance

    document_maintenance.mark_interrupted(drafts_db())
    from . import ingestions

    ingestions.mark_interrupted()

    # The .vec files are re-derivable from the substrate, so a backup may omit
    # them while keeping the *_vector_ids mappings in the DB. When a .vec is
    # missing (a fresh checkout, or a restore of such a backup), marked dirty,
    # built by another embedder, or a snapshot of another database state, rebuild
    # the index by re-embedding, or search could silently use vectors that
    # diverge from the populated substrate.
    _report("indexing", "Loading the vector indexes")
    index_path = data_dir / STATEMENT_INDEX
    index = load_or_rebuild(
        index_path,
        label="statement",
        rows=store.all_statements_with_text,
        mapped=store.statement_vector_texts,
        get_id=store.get_vector_id,
        next_id=store.next_vector_id,
        set_id=store.set_vector_id,
    )

    name_index_path = data_dir / NAME_INDEX
    name_index = load_or_rebuild(
        name_index_path,
        label="name",
        rows=store.list_all_names,
        mapped=store.name_vector_texts,
        get_id=store.get_name_vector_id,
        next_id=store.next_name_vector_id,
        set_id=store.set_name_vector_id,
        on_load=prune_stranded_name_vectors,
    )

    _report("starting", "Starting background workers")
    runtime.ctx = AppContext(
        data_dir=data_dir,
        index=index,
        index_path=index_path,
        name_index=name_index,
        name_index_path=name_index_path,
        layout_baker=baker,
        partial_restore=partial_restore,
    )

    pending_statements = store.count_pending_statements(db())
    pending_names = store.count_pending_names(db())
    if pending_statements or pending_names:
        index_logger.info(
            "pending embeddings: %d statement(s), %d name(s)",
            pending_statements,
            pending_names,
        )

    # Both transports funnel through init, so the workers start here, each on
    # its own thread and connection.
    if background_work:
        from .. import embedding_worker, mention_worker

        mention_worker.start(data_dir)
        embedding_worker.start()
    from .. import doc_runs

    if quarantine.active():
        readmitted = 0
        failed = docs_store.fail_unfinished(
            drafts_db(), doc_runs.QUARANTINE_RESTART_ERROR
        )
    else:
        readmitted, failed = doc_runs.resume_after_restart(drafts_db())
    if readmitted or failed:
        logger.warning(
            "documentation runs interrupted by restart: re-admitted %d, failed %d",
            readmitted,
            failed,
        )
    if quarantine.active():
        logger.warning(
            "quarantine: background AI workers, draft review and GitHub delivery "
            "are off"
        )
        return
    if not background_work:
        return
    from .. import audience_labelling, curation_pass

    audience_labelling.start(data_dir)
    curation_pass.start(data_dir)
    draft_review_runs.start_sweeper()
    document_maintenance.start()


def stop_workers() -> None:
    """Stop the background workers `init` started. Each stop is a no-op for a
    worker that never ran."""
    from .. import (
        audience_labelling,
        curation_pass,
        document_maintenance,
        draft_review_runs,
        embedding_worker,
        mention_worker,
    )
    from ..docgen import site_uploads

    site_uploads.drain()
    mention_worker.stop()
    embedding_worker.stop()
    audience_labelling.stop()
    curation_pass.stop()
    draft_review_runs.stop_sweeper()
    document_maintenance.stop()
