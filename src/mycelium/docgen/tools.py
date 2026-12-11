"""Tool wiring for the inner model.

Four kinds of tool reach the model contexts:

  * the substrate READ primitives the docgen prompts name (`READ_TOOLS`).
    `ask/substrate.py` decides what a read is; this list decides which reads a
    writer is offered, because every offered schema is sent on every turn and
    a tool no prompt mentions costs tokens without being used;
  * `report_knowledge_gap`, named explicitly because it is the one thing
    `ask/substrate.py` deliberately withholds. It carries `role="reader"` but
    writes a knowledge-gap record, so auto-discovery excludes it and every
    loop that wants it says so. A generation run wants it: a guideline
    section the substrate cannot support is a gap to file, not a paragraph to
    invent;
  * one writer **terminal** tool, `emit_document`, which is how the model hands
    the finished document to the harness; and
  * the isolated reviewer's sole tool, `record_review`. It never shares a
    context or a tool list with the writer.

There is no write tool and no `draft_id` splice, so nothing a documentation
run produces can reach the substrate.

`emit_document` takes a title, a body, and the statement ids the body rests
on. It does NOT take a slug: the page's identity is derived from the title by
the harness, so two runs that agree on the title agree on the page without
the model having to remember a naming convention.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import JsonValue

from ..agentloop import read_tool_defs
from ..ask.substrate import ToolSpec
from .schema import FLOW_DEFINITIONS, FlowDefinition, ReviewCheck, ReviewFinding

EMIT_TOOL = "emit_document"
GAP_TOOL = "report_knowledge_gap"
RESOLVE_TOOL = "choose_guideline_set"
REVIEW_TOOL = "record_review"
#: A documentation-only read, added by `reads.DocumentationSubstrate` rather
#: than discovered from the server's tools.
PREVIEW_TOOL = "preview_flow"

#: The reads the system prompt, the doctrine and the shipped guidance tell a
#: writer to use; recon runs `search_statements`.
#: `tests/test_docgen_prompts.py` fails when served guidance names a tool
#: outside this set.
READ_TOOLS = frozenset(
    {
        "search_statements",
        "get_statements",
        "get_entity",
        "list_statements",
        "grep_statements",
        "discover_facts",
        "list_link_types",
        "list_entity_link_types",
        "list_statement_kinds",
        PREVIEW_TOOL,
    }
)

_EMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "title": {
            "type": "string",
            "description": (
                "The document's title, as a reader would see it. The page's "
                "stable identity is derived from it, so title the topic — "
                "'Configuring single sign-on' — rather than the request."
            ),
        },
        "body": {
            "type": "string",
            "description": (
                "The finished document in Markdown, written against the "
                "guideline set's template. Complete as it stands — nothing "
                "downstream edits it, fills a placeholder, or resolves a "
                "'TODO'. Link a concept as [[Name]] or [[Name|text shown]]. "
                "Place a flow from `flows` with a fenced block whose info "
                "string is `flow` and whose only content is the flow's name."
            ),
        },
        "statement_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "The substrate statement ids (stm_…) this body rests on. "
                "Every one must be a statement you actually read during this "
                "run. A document with none is refused rather than recorded, "
                "and so is one citing an id this run never retrieved — an "
                "unsourced document is worse than no document."
            ),
        },
        "gaps": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "What the template asked for that the substrate could not "
                "supply, and anything you marked as needing verification. "
                "Report each through report_knowledge_gap as you meet it; "
                "this is your own summary of the same ground."
            ),
        },
        "flows": {
            "type": "array",
            "description": (
                "Optional. The flows the body places: each is drawn by the "
                "server from the stored links that follow from `start`, as "
                "preview_flow shows it. Every flow here must be placed in "
                "the body, and every placement must name one. On a revision "
                "this list replaces the document's stored flows."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "What the body's placement names: lowercase "
                            "letters, digits and hyphens, unique in this list."
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": "The flow's caption, as a reader sees it.",
                    },
                    "start": {
                        "type": "string",
                        "description": "The statement id (stm_…) the flow starts from.",
                    },
                    "stop": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Statement ids the drawing does not continue "
                            "past; may be empty."
                        ),
                    },
                },
                "required": ["name", "title", "start", "stop"],
            },
        },
    },
    "required": ["title", "body", "statement_ids", "gaps"],
}

_GAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "text": {
            "type": "string",
            "description": (
                "What the substrate could not answer, in enough detail that a "
                "curator can act on it: the topic, what the template needed, "
                "and which searches came back empty."
            ),
        }
    },
    "required": ["text"],
}


def emit_tool_def() -> dict[str, object]:
    """The single terminal tool. `strict` guarantees schema-valid inputs."""
    return {
        "name": EMIT_TOOL,
        "description": (
            "Conclude by handing the harness the finished document: its "
            "title, its Markdown body, and the statement ids the body rests "
            "on. Call this EXACTLY ONCE, and only once every section either "
            "rests on statements you retrieved or is honestly marked. The "
            "harness stores what you hand it — there is no later editing "
            "pass."
        ),
        "strict": True,
        "input_schema": _EMIT_SCHEMA,
    }


def gap_tool_def() -> dict[str, object]:
    """`report_knowledge_gap`, the one reader-role write the loop offers."""
    return {
        "name": GAP_TOOL,
        "description": (
            "File a gap in the knowledge base for a human curator. Call this "
            "whenever the guideline set asks for something the substrate does "
            "not hold — a section with no statements behind it, a "
            "contradiction between two, a fact you could only supply from "
            "your own prior knowledge. Filing it is what you do INSTEAD of "
            "writing the fact. Not terminal: keep going afterwards."
        ),
        "strict": True,
        "input_schema": _GAP_SCHEMA,
    }


def resolve_tool_def(
    catalogue: dict[str, list[str]], preferred: str | None
) -> dict[str, object]:
    """The forced tool of the resolution turn, built from the live catalogue.

    The enums ARE the store's contents, so a set added in documentation
    settings is selectable on the next run and the model cannot name one
    that does not exist. `document_type` spans every set's
    types because a strict schema has no way to say "depends on the other
    field" — the pair is checked against the catalogue afterwards, and a
    mismatched pair is sent back rather than accepted.
    """
    sets = sorted(catalogue)
    types = sorted({t for slots in catalogue.values() for t in slots})
    hint = (
        f" This instance prefers '{preferred}' when nothing in the request "
        "points elsewhere."
        if preferred in catalogue
        else ""
    )
    return {
        "name": RESOLVE_TOOL,
        "description": (
            "Choose the guideline set and the document type this request "
            "should be written against, from what is configured." + hint
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "guideline_set": {"type": "string", "enum": sets},
                "document_type": {
                    "type": "string",
                    "enum": types,
                    "description": (
                        "Must be one the chosen set actually has a template "
                        "for; the listing in the message says which."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "One sentence: what in the request decided it.",
                },
            },
            "required": ["guideline_set", "document_type", "reason"],
        },
    }


def review_tool_def(*, check_exposure: bool) -> dict[str, object]:
    """The reviewer's one forced tool, shaped only for checks it can run.

    Omitting exposure altogether when the set has no rules makes
    ``unchecked`` a property of the harness request, not a verdict the model
    can assert or contradict.
    """

    check_schema = {
        "type": "object",
        "additionalProperties": False,
        "description": (
            "Report pass with no findings. Report fail only with findings "
            "that name both what failed and where in the document it failed. "
            "A reviewer who cannot point at the problem does not have one."
        ),
        "properties": {
            "status": {"type": "string", "enum": ["pass", "fail"]},
            "findings": {
                "type": "array",
                "description": (
                    "Actionable failures. A check with no findings is a pass; "
                    "each finding must name what failed and where it appears."
                ),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "where": {
                            "type": "string",
                            "description": (
                                "A section heading or quoted phrase locating "
                                "the problem in the document."
                            ),
                        },
                        "problem": {
                            "type": "string",
                            "description": "What failed at that location.",
                        },
                    },
                    "required": ["where", "problem"],
                },
            },
        },
        "required": ["status", "findings"],
    }
    properties = {"conformance": check_schema}
    if check_exposure:
        properties = {"exposure": check_schema, **properties}
    checks = "two independent checks" if check_exposure else "conformance check"
    return {
        "name": REVIEW_TOOL,
        "description": (
            f"Record the {checks} on the finished document. Call exactly once "
            "after reviewing it."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties),
        },
    }


def build_tools(read_specs: list[ToolSpec]) -> list[dict[str, object]]:
    """Full tool list handed to the model: the allowed read primitives, the
    knowledge-gap report, and the emit terminal."""
    offered = [spec for spec in read_specs if spec.name in READ_TOOLS]
    return read_tool_defs(offered) + [gap_tool_def(), emit_tool_def()]


def parse_emit_input(
    data: dict[str, JsonValue],
) -> tuple[str, str, list[str], list[str]]:
    """Parse an `emit_document` tool input into (title, body, ids, gaps).

    Wire shape only — raises `ValueError` for the loop's re-prompt path. What
    makes a document *acceptable* (ids present, ids actually retrieved, a
    title that yields a slug) is the loop's gate, not this function's, because
    those are re-promptable judgements about the run rather than malformed
    JSON.
    """
    if not isinstance(data, dict):
        raise ValueError("emit_document input is not an object")
    title = data.get("title")
    if not isinstance(title, str):
        raise ValueError("title must be a string")
    body = data.get("body")
    if not isinstance(body, str):
        raise ValueError("body must be a string")
    ids = _str_list(data.get("statement_ids"))
    gaps = _str_list(data.get("gaps"))
    return title.strip(), body, ids, gaps


def parse_emit_flows(data: dict[str, JsonValue]) -> list[FlowDefinition]:
    """The flows an `emit_document` input submits; none when it has no `flows`.

    Wire shape only, as `parse_emit_input`: whether a flow may stand is the
    loop's gate."""
    flows = data.get("flows")
    return FLOW_DEFINITIONS.validate_python([] if flows is None else flows)


def parse_review_input(
    data: dict[str, JsonValue], *, check_exposure: bool
) -> tuple[ReviewCheck, ReviewCheck]:
    """Parse review wire input into ``(exposure, conformance)``.

    Wire shape only — raises ``ValueError`` for the loop's closed-gate path.
    Whether the checks amount to a passing review is the loop's judgement;
    this function only reconciles labels with the findings that constitute
    their evidence.
    """
    if not isinstance(data, dict):
        raise ValueError("record_review input is not an object")
    conformance = _parse_review_check(data.get("conformance"), "conformance")
    if check_exposure:
        exposure = _parse_review_check(data.get("exposure"), "exposure")
    else:
        exposure = ReviewCheck(status="unchecked")
    return exposure, conformance


def _parse_review_check(value: Any, name: str) -> ReviewCheck:
    if not isinstance(value, dict):
        raise ValueError(f"{name} review is not an object")
    raw_status = value.get("status")
    if raw_status not in ("pass", "fail"):
        raise ValueError(f"{name} status must be pass or fail")
    status: Literal["pass", "fail"] = "pass" if raw_status == "pass" else "fail"
    raw_findings = value.get("findings")
    if not isinstance(raw_findings, list):
        raise ValueError(f"{name} findings must be an array")
    findings: list[ReviewFinding] = []
    for raw in raw_findings:
        if not isinstance(raw, dict):
            raise ValueError(f"{name} finding is not an object")
        where = raw.get("where")
        problem = raw.get("problem")
        if not isinstance(where, str) or not isinstance(problem, str):
            raise ValueError(f"{name} finding needs string where and problem")
        where = where.strip()
        problem = problem.strip()
        # Blank text is the content-free verdict the bare-fail branch absorbs.
        # Drop one fumbled finding rather than closing the gate on the document.
        if not where or not problem:
            continue
        findings.append(ReviewFinding(where=where, problem=problem))

    # Findings are the evidence and the label is not. Reconcile a model that
    # called evidence a pass instead of trusting the contradictory label.
    if findings:
        status = "fail"
    elif status == "fail":
        # A bare fail gives the writer only "try again". Preserve the failure
        # but manufacture the actionable fact that the reviewer named none.
        findings.append(
            ReviewFinding(
                where="the document (no location supplied)",
                problem="the reviewer failed this check without naming a problem",
            )
        )
    return ReviewCheck(status=status, findings=findings)


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]
