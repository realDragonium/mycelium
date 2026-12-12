"""A workspace-export corpus with internal-only parts, and a documentation
run context scoped to one audience of it."""

import time
from dataclasses import dataclass

import pytest

from mycelium import audience_scope, store
from mycelium.agentloop import RunTrace
from mycelium.ask.substrate import InProcessSubstrate
from mycelium.audiences import Audience
from mycelium.docgen import loop, reads
from mycelium.docgen.config import DocgenConfig
from mycelium.docgen.trace import TraceBuilder

INTERNAL = Audience("internal-technical", "Internal technical", "internal", "All.", 1)
EXTERNAL = Audience(
    "external-technical", "External technical", "external", "Integrators.", 1
)


@pytest.fixture
def db(tmp_path):
    conn = store.connect(tmp_path / "mycelium.db")
    store.migrate(conn)
    store.use_substrate_connection(conn)
    try:
        yield conn
    finally:
        store.reset_substrate()
        conn.close()


@dataclass(frozen=True)
class Corpus:
    export: str
    csv: str
    invoice: str
    audit: str
    requested: str
    queued: str
    ready: str
    failed: str
    expired: str
    sso: str
    retention: str


def _corpus(conn) -> Corpus:
    """A workspace export: requested, queued, then ready when single sign-on
    is enforced, or failed. Only internal readers see the failure and the
    retention rule that gates the link's expiry."""
    export = store.create_entity(conn, "A download of a workspace's data.")
    store.create_name(conn, "workspace export", export)
    csv = store.create_entity(conn, "The export as comma-separated rows.")
    store.create_name(conn, "csv export", csv)
    invoice = store.create_entity(conn, "A bill sent to a customer.")
    store.create_name(conn, "invoice", invoice)
    audit = store.create_entity(conn, "The record of who did what.")
    store.create_name(conn, "audit log", audit)
    store.insert_entity_links(
        conn, [(export, csv, "contains"), (export, audit, "uses")]
    )

    texts: dict[str, str] = {}

    def statement(kind: str, text: str, *, public: bool = True) -> str:
        statement_id = store.create_statement(conn, kind, text)
        texts[statement_id] = text
        if public:
            store.audience_labels.set_label(
                conn, statement_id, [INTERNAL.id, EXTERNAL.id], source="ai", reason="r"
            )
        return statement_id

    requested = statement("event", "A member requests a workspace export.")
    queued = statement("event", "The workspace export is queued.")
    ready = statement("event", "The workspace export is ready with every invoice.")
    failed = statement("event", "The workspace export fails on worker b.", public=False)
    expired = statement("event", "The download link of the workspace export expires.")
    sso = statement("state", "Single sign-on is enforced.")
    retention = statement("state", "Retention is set to seven days.", public=False)
    statement("state", "A csv export holds one row per invoice.")
    statement("event", "The audit log records each workspace export.")

    index = store.build_name_index(conn)
    for statement_id, text in texts.items():
        store.derive_mentions(conn, statement_id, text, index)
    store.insert_links(
        conn,
        [
            (requested, queued, "proceeds", None),
            (queued, ready, "proceeds", {"statement_id": sso}),
            (queued, failed, "on-failure", None),
            (ready, expired, "proceeds", {"statement_id": retention}),
        ],
    )
    conn.commit()
    return Corpus(
        export=export,
        csv=csv,
        invoice=invoice,
        audit=audit,
        requested=requested,
        queued=queued,
        ready=ready,
        failed=failed,
        expired=expired,
        sso=sso,
        retention=retention,
    )


def _substrate() -> reads.DocumentationSubstrate:
    return reads.DocumentationSubstrate(InProcessSubstrate())


def _context(audience: Audience) -> loop._RunContext:
    config = DocgenConfig.from_env()
    scoped = audience_scope.scoped(_substrate(), audience)
    return loop._RunContext(
        prompt="Explain workspace exports",
        client=None,
        substrate=scoped,
        report_gap=lambda text: {},
        config=config,
        trace=TraceBuilder(run=RunTrace.for_config(config)),
        start=time.monotonic(),
        review_instructions="",
        visible_ids=scoped.scope.statement_ids,
        audience=audience,
    )
