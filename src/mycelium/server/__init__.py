"""MCP server exposing the Mycelium substrate over stdio.

Tools are registered with the local `@tool` decorator (not the bare
`mcp.tool()`) so they show up in the HTTP transport in `mycelium/http/`
and in the in-process loops. Only the names in `MCP_TOOLS` are also
advertised over MCP: every MCP client pays for each schema it is sent, so
that surface is a deliberate, documented subset (`docs/MCP_TOOLS.md`).
"""

from __future__ import annotations

from ..admission import limiter_for
from ..runtime import db, drafts_db
from .agent_tasks import (
    claim_agent_task,
    get_agent_task,
    read_for_agent_task,
    release_agent_task,
    submit_agent_task,
)
from .audience_tools import curate_audiences, get_audiences, manage_audiences
from .authoring import (
    delete_statement,
    merge_statements,
    patch_statement,
    replace_text,
    upsert_statement,
    upsert_statements,
)
from .curation import claim_curation_work, release_curation_work
from .documentation import (
    cancel_documentation_run,
    deliver_document,
    get_document_revision,
    get_documentation_plan,
    get_documentation_run,
    get_generated_document,
    list_document_revisions,
    list_documentation_destinations,
    list_documentation_models,
    list_documentation_runs,
    list_generated_documents,
    record_document_publication,
    request_documentation,
    request_documentation_plan,
    retry_documentation_run,
    revise_document,
    set_website_page,
)
from .documentation_work import (
    decide_documentation_plan,
    get_document_history,
    list_documentation,
    retry_documentation,
)
from .draft_application import (
    DraftOpsRejectedError,
    DraftReplay,
    RejectedStatement,
    ReviewedApplicationReceipt,
    apply_draft,
    apply_reviewed_draft,
    approve_draft,
    embed_draft_ahead,
)
from .draft_decisions import DraftDecision, reopen_draft, review_draft
from .draft_review import (
    DraftCorrectionReceipt,
    DraftOperationFinding,
    DraftReviewInspection,
    DraftReviewRecord,
    KnowledgePrecondition,
    append_draft_correction,
    inspect_draft_review,
    record_draft_review,
)
from .drafts import (
    answer_draft_review,
    attach_draft_source,
    discard_draft_op,
    find_my_draft_by_source,
    get_draft,
    list_drafts,
    list_my_drafts,
    manage_draft_review_backlog,
    open_draft,
    request_draft_review,
    revise_draft_operation,
    set_draft_review_evidence,
    set_operation_evidence,
    strike_draft_operation,
    submit_draft,
    withdraw_draft,
)
from .entities import (
    add_entity_links,
    delete_entity,
    get_entity,
    list_entities,
    merge_entities,
    remove_entity_links,
    search_entities,
    upsert_entity,
)
from .gaps import list_knowledge_gaps, report_knowledge_gap, update_knowledge_gap
from .health import get_knowledge_health, unblock_automation
from .history import get_history
from .ingestions import list_ingestions, request_ingestion, retry_ingestion
from .links import add_links, remove_links
from .lookups import get_statements, grep_statements, list_statements, retrieve_context
from .media import create_media_upload, edit_media, list_media
from .model_loops import ask, connect_statements, ingest
from .names import (
    delete_name,
    find_entity_duplicates,
    get_mention_candidates,
    move_name,
    rename_name,
    upsert_name,
)
from .names_workspace import edit_names, get_names_workspace
from .prompt_texts import (
    get_prompt_text,
    list_prompt_texts,
    retire_prompt_text,
)
from .publications import search_published_documents
from .registry import _ORIG_SIGNATURES, MCP_TOOLS, TOOLS, mcp, publish, tool
from .search import (
    SNIPPET_CHARS,
    discover_facts,
    find_duplicates,
    find_statement_connections,
    search_statements,
)
from .settings import edit_prompt_text, get_settings
from .specs import (
    BatchStatementSpec,
    EdgeSpec,
    EntityEdgeSpec,
    IncomingLinkSpec,
    LinkSpec,
    ResultLimit,
)
from .startup import init
from .vocabulary import (
    ALIAS_PROVENANCE,
    delete_entity_link_type,
    delete_link_type,
    delete_link_type_alias,
    delete_statement_kind,
    edit_vocabulary,
    list_entity_link_types,
    list_link_type_aliases,
    list_link_types,
    list_statement_kinds,
    upsert_entity_link_type,
    upsert_link_type,
    upsert_link_type_alias,
    upsert_statement_kind,
)
from .writing_profiles import (
    get_writing_profile,
    list_writing_profiles,
    restore_writing_profile,
    retire_writing_profile,
    save_writing_profile,
)

#: The public names, tools first: their order here is the order `publish` gives
#: `TOOLS`, and so the order of every surface built from it.
__all__ = [
    "get_mention_candidates",
    "search_statements",
    "find_statement_connections",
    "ask",
    "ingest",
    "request_ingestion",
    "list_ingestions",
    "retry_ingestion",
    "connect_statements",
    "claim_curation_work",
    "release_curation_work",
    "claim_agent_task",
    "read_for_agent_task",
    "submit_agent_task",
    "release_agent_task",
    "get_agent_task",
    "cancel_documentation_run",
    "request_documentation",
    "request_documentation_plan",
    "get_documentation_plan",
    "retry_documentation_run",
    "revise_document",
    "list_document_revisions",
    "get_document_revision",
    "list_documentation_models",
    "list_documentation_runs",
    "get_documentation_run",
    "list_generated_documents",
    "get_generated_document",
    "search_published_documents",
    "deliver_document",
    "record_document_publication",
    "set_website_page",
    "list_documentation_destinations",
    "list_documentation",
    "get_document_history",
    "retry_documentation",
    "decide_documentation_plan",
    "upsert_entity",
    "upsert_statement",
    "upsert_statements",
    "replace_text",
    "patch_statement",
    "upsert_name",
    "merge_entities",
    "move_name",
    "rename_name",
    "delete_name",
    "delete_entity",
    "merge_statements",
    "delete_statement",
    "add_links",
    "remove_links",
    "get_statements",
    "retrieve_context",
    "get_entity",
    "list_entities",
    "search_entities",
    "list_statements",
    "find_duplicates",
    "find_entity_duplicates",
    "discover_facts",
    "list_link_types",
    "add_entity_links",
    "remove_entity_links",
    "list_statement_kinds",
    "list_entity_link_types",
    "upsert_statement_kind",
    "delete_statement_kind",
    "upsert_link_type",
    "delete_link_type",
    "upsert_link_type_alias",
    "delete_link_type_alias",
    "list_link_type_aliases",
    "upsert_entity_link_type",
    "delete_entity_link_type",
    "edit_vocabulary",
    "grep_statements",
    "report_knowledge_gap",
    "list_knowledge_gaps",
    "update_knowledge_gap",
    "get_knowledge_health",
    "unblock_automation",
    "get_history",
    "get_names_workspace",
    "edit_names",
    "get_audiences",
    "manage_audiences",
    "curate_audiences",
    "get_prompt_text",
    "list_prompt_texts",
    "retire_prompt_text",
    "list_writing_profiles",
    "get_writing_profile",
    "save_writing_profile",
    "retire_writing_profile",
    "restore_writing_profile",
    "get_settings",
    "edit_prompt_text",
    "open_draft",
    "submit_draft",
    "request_draft_review",
    "set_draft_review_evidence",
    "set_operation_evidence",
    "list_media",
    "create_media_upload",
    "edit_media",
    "list_my_drafts",
    "list_drafts",
    "review_draft",
    "reopen_draft",
    "get_draft",
    "attach_draft_source",
    "find_my_draft_by_source",
    "revise_draft_operation",
    "strike_draft_operation",
    "discard_draft_op",
    "withdraw_draft",
    "answer_draft_review",
    "manage_draft_review_backlog",
    "inspect_draft_review",
    "append_draft_correction",
    "record_draft_review",
    "apply_reviewed_draft",
    "MCP_TOOLS",
    "TOOLS",
    "limiter_for",
    "mcp",
    "tool",
    "init",
    "run",
    "BatchStatementSpec",
    "EdgeSpec",
    "EntityEdgeSpec",
    "IncomingLinkSpec",
    "LinkSpec",
    "ResultLimit",
    "SNIPPET_CHARS",
    "ALIAS_PROVENANCE",
    "KnowledgePrecondition",
    "DraftOperationFinding",
    "DraftReviewRecord",
    "DraftReviewInspection",
    "DraftCorrectionReceipt",
    "DraftDecision",
    "ReviewedApplicationReceipt",
    "DraftReplay",
    "DraftOpsRejectedError",
    "RejectedStatement",
    "apply_draft",
    "approve_draft",
    "embed_draft_ahead",
    # The in-process draft emitter checks payloads against the write signatures.
    "_ORIG_SIGNATURES",
    "db",
    "drafts_db",
]


publish(__all__)


def run() -> None:
    mcp.run(transport="stdio")
