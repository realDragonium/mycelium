"""The discriminated output contract for `docgen`.

`run_docgen` returns exactly one of `DocumentWritten | NothingWritten`. These
are the shapes `doc_runs` persists: it reads `outcome` to decide the run's
terminal state, hands the document fields to `docs_store.upsert_document`,
and records `reason` on a refusal. The review record travels with the
document, so reaching the persistent shape proves that the gate ran.

Neither shape carries an id. The loop decides *what the document says*; where
it lands — the `gdc_…` row, its `last_run_id` — is the executor's business,
which is what keeps the loop provable without a database.

Both shapes carry the resolved `guideline_set` / `document_type`, including
the refusal: a run that chose a set and then found nothing to say has still
made that choice, and the row should show it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .flows import Drawing


class FlowDefinition(BaseModel):
    """A flow as a writer submits it beside the body, which places it by name."""

    model_config = ConfigDict(extra="forbid")

    name: str
    title: str
    start: str
    stop: list[str] = []


class StoredFlow(FlowDefinition):
    """A submitted flow with the drawing made of it inside the audience."""

    drawing: Drawing


class StoredLink(BaseModel):
    """A concept link of a body: the name as written and the concept it matched."""

    model_config = ConfigDict(extra="forbid")

    name: str
    entity_id: str


class RefusedDraft(BaseModel):
    """What an earlier attempt at a request submitted and had refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    body: str
    flows: tuple[StoredFlow, ...] = ()


FLOW_DEFINITIONS: TypeAdapter[list[FlowDefinition]] = TypeAdapter(list[FlowDefinition])
STORED_FLOWS: TypeAdapter[list[StoredFlow]] = TypeAdapter(list[StoredFlow])
STORED_LINKS: TypeAdapter[list[StoredLink]] = TypeAdapter(list[StoredLink])


def revision_flows(row: sqlite3.Row) -> list[StoredFlow]:
    """The flows stored with a `generated_document_revisions` row."""
    return STORED_FLOWS.validate_json(row["flows"] or "[]")


def revision_links(row: sqlite3.Row) -> list[StoredLink]:
    """The resolved concept links stored with a `generated_document_revisions` row."""
    return STORED_LINKS.validate_json(row["concept_links"] or "[]")


@dataclass(frozen=True)
class ExistingDocument:
    id: str
    title: str
    guideline_set: str
    document_type: str
    slug: str = ""
    body_digest: str = ""
    locale: str | None = None


@dataclass(frozen=True)
class TranslationSource:
    document_id: str
    revision: int
    title: str
    body: str
    statement_ids: tuple[str, ...]
    audience_id: str | None


@dataclass(frozen=True)
class CurrentDocument:
    body: str
    content_revision: str | None = None
    #: The flows stored with the revision being revised.
    flows: tuple[StoredFlow, ...] = ()
    #: The statements that revision cites.
    statement_ids: tuple[str, ...] = ()


#: Where a pull request stands at its destination.
PullRequestState = Literal["open", "merged", "closed"]


@dataclass(frozen=True)
class RevisionTarget:
    document: ExistingDocument
    revision: int
    #: The text the revision starts from.
    current: CurrentDocument


class ReviewFinding(BaseModel):
    """One actionable reason a review check failed."""

    #: Where in the document the problem is — a section heading or a quoted
    #: phrase. A finding a writer cannot locate is not actionable.
    where: str
    #: What failed, in the reviewer's own words.
    problem: str


class ReviewCheck(BaseModel):
    """One independently reported side of the review gate."""

    status: Literal["pass", "fail", "unchecked"]
    findings: list[ReviewFinding] = Field(default_factory=list)


class ReviewRecord(BaseModel):
    """The review gate's verdict carried by a terminal outcome."""

    #: Whether the text respects what this guideline set may reveal.
    #: `unchecked` when the set states no exposure rules.
    exposure: ReviewCheck
    #: Whether it matches the template and the document type's expectations.
    conformance: ReviewCheck
    #: How many times a written document was put to the reviewer. 1 is a
    #: clean first pass; 2 means the retry fired.
    attempts: int
    passed: bool


class DocumentWritten(BaseModel):
    outcome: Literal["document_written"] = "document_written"
    #: Stable identity of the page. Derived from the title by the harness,
    #: never chosen by the model — see `loop._slug`.
    slug: str
    title: str
    body: str
    #: Statement ids the body rests on. Never empty: a document with none is
    #: refused rather than recorded.
    statement_ids: list[str] = Field(default_factory=list)
    #: The cited statements' text when the document was reviewed, by id: the
    #: baseline a later edit to one of them makes this document out of date
    #: against. None when the review could not read them.
    cited_statements: dict[str, str] | None = None
    #: The body's concept links that matched one concept its audience may see.
    concept_links: list[StoredLink] = Field(default_factory=list)
    #: The flows the body places, drawn inside the audience at submission.
    flows: list[StoredFlow] = Field(default_factory=list)
    guideline_set: str
    document_type: str
    #: The independent gate that accepted this exact document.
    review: ReviewRecord
    #: What the guideline set asked for that the substrate could not supply —
    #: the run's own account, which is NOT a receipt. What actually reached a
    #: curator's queue is `trace["reported_gaps"]`, and the two are kept apart
    #: there precisely because a run can declare a gap at emit time that it
    #: never filed (a forced finalize has no turn left to file one in).
    gaps: list[str] = Field(default_factory=list)
    #: tool calls + args, op count, latency, tokens, grounding.
    trace: dict[str, object] = Field(default_factory=dict)


class NothingWritten(BaseModel):
    outcome: Literal["nothing_written"] = "nothing_written"
    #: Why no document was produced — unresolvable guideline set, a missing
    #: template row, an emit that never carried statement ids, a degraded
    #: finalize.
    reason: str
    guideline_set: str | None = None
    document_type: str | None = None
    #: Present only when a written document reached and failed the review gate.
    review: ReviewRecord | None = None
    #: The refused draft, present only when one was written and the gate turned
    #: it down. Nothing publishes a stored document on its own, so keeping the
    #: text costs no exposure and is what lets a person judge the refusal
    #: instead of paying for another run to see a different document.
    title: str | None = None
    body: str | None = None
    #: What the refused draft's body refers to, kept beside it as a stored
    #: revision keeps them.
    concept_links: list[StoredLink] = Field(default_factory=list)
    flows: list[StoredFlow] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    trace: dict[str, object] = Field(default_factory=dict)


DocgenResult = DocumentWritten | NothingWritten
