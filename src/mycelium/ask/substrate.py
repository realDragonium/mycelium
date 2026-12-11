"""The in-process substrate seam.

The reasoning loop depends only on this thin interface — it never imports
`server`/`store` directly. The one concrete implementation calls the registered
read primitives *as code* in the same process (no MCP loopback, no network).

Tools are **discovered**, not hardcoded: every reader-role function on
`server.TOOLS` that is a side-effect-free substrate read is exposed, its Claude
tool schema generated from the primitive's real signature. Adding a future read
primitive requires no change here.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import create_model

from .events import AskCancelled

#: Reader-role tools the inner model loop is not offered, for one of two
#: reasons.
#:
#: This is a denylist, not an allowlist: a new read primitive is auto-discovered
#: and offered without editing this set, which is what keeps the "discover,
#: don't hardcode" guarantee. The cost is that a tool belonging here arrives
#: offered, so `tests/test_ask.py` pins the offered set exactly.
#:
#: Some are not reads at all: `report_knowledge_gap` writes a record despite its
#: role, and `ask` is this tool itself.
#:
#: The rest read something real, but not the thing a loop reasons from. They
#: return facts about this Mycelium instance: what its runs did, what a drafter
#: is holding, how it is configured, where it reads and writes.
#:
#: The test for a new reader tool, so the next one needs no judgement call: does
#: what it returns describe the domain the substrate is about, or does it
#: describe this instance? Statements, entities and links describe the domain,
#: and so does the vocabulary they are written in, which is why the link type
#: and statement kind readers stay offered even though seeding leaves them
#: populated on an empty substrate. A run row, a draft, a prompt row and a
#: configured source describe the instance.
_NON_READ_READER_TOOLS = frozenset(
    {
        "report_knowledge_gap",  # role=reader but WRITES a knowledge-gap record
        "ask",  # this tool itself, avoiding recursion
        "list_my_drafts",  # draft-session state
        "get_draft",  # draft-session state
        "get_draft_review_run",  # internal review state
        "list_documentation_runs",  # documentation run history
        "get_documentation_run",  # documentation run state
        "get_documentation_plan",  # documentation plan state
        "list_documentation_models",  # provider configuration
        "list_generated_documents",  # generated projections
        "get_generated_document",  # generated document state
        "list_document_revisions",  # generated document history
        "get_document_revision",  # generated document history
        "list_documentation_destinations",  # deployment configuration
        "list_prompt_texts",  # prompt configuration
        "get_prompt_text",  # prompt configuration
        "list_writing_profiles",  # documentation configuration
        "get_writing_profile",  # documentation configuration
        "list_documentation",  # documentation workspace state
        "get_document_history",  # generated document history
        "get_knowledge_health",  # curation state
        "list_knowledge_gaps",  # curation state
        "get_history",  # the instance's change log
        "get_names_workspace",  # curation state
        "get_audiences",  # audience configuration and labels
        "get_settings",  # instance configuration
        # Ignores audience labels; a documentation run is offered its
        # audience's media by its harness.
        "list_media",
    }
)

#: Injected by the @tool wrapper onto draftable list tools; not a real read
#: parameter, so it's hidden from the inner model.
_HIDDEN_PARAMS = frozenset({"draft_id"})


@dataclass(frozen=True)
class ToolSpec:
    """A discovered read primitive, bridged to a Claude tool definition."""

    name: str
    description: str
    input_schema: dict


class SubstrateReader(Protocol):
    """The seam the loop depends on."""

    def tool_specs(self) -> list[ToolSpec]: ...

    def call(self, name: str, arguments: dict[str, Any]) -> Any: ...


class SubstrateError(RuntimeError):
    """A substrate read failed twice (after one retry). The loop renders this
    as an error tool_result rather than throwing to the caller."""


def _json_schema_for(func: Callable[..., Any]) -> dict:
    """Build a JSON Schema for a primitive's parameters from its signature.

    Mirrors how `http/tool_routes.py` derives a pydantic body model from the same
    signature, then emits JSON Schema for the Anthropic tool definition.
    """
    sig = inspect.signature(func)
    try:
        hints = inspect.get_annotations(func, eval_str=True)
    except Exception:  # noqa: BLE001 — best-effort; fall back to str typing
        hints = {}

    fields: dict[str, tuple[Any, Any]] = {}
    for name, param in sig.parameters.items():
        if name in _HIDDEN_PARAMS:
            continue
        annotation = hints.get(name, str)
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[name] = (annotation, default)

    # pydantic's overloads can't tell **fields apart from its __config__-style
    # keywords, so no overload matches a plain field mapping.
    model = create_model(func.__name__ + "Args", **fields)  # type: ignore[call-overload]
    schema: dict[str, object] = model.model_json_schema()
    schema.pop("title", None)
    schema["type"] = "object"
    return schema


def _description_for(func: Callable[..., Any]) -> str:
    doc = inspect.getdoc(func) or f"Read primitive `{func.__name__}`."
    # Keep tool descriptions compact — the inner model has the whole set.
    return doc.strip()[:1500]


class InProcessSubstrate:
    """Calls `server`'s registered read primitives directly, in-process.

    `server_module` is injectable so tests can supply a stub registry; in
    production it is `mycelium.server` (its globals must be `init()`-ialised).
    """

    def __init__(self, server_module: Any | None = None) -> None:
        if server_module is None:
            from .. import server as server_module  # lazy: avoid import cycle
        self._server = server_module
        self._funcs: dict[str, Callable[..., Any]] = {}
        self._specs: list[ToolSpec] = []
        self._discover()

    def _discover(self) -> None:
        for wrapper in getattr(self._server, "TOOLS", []):
            name = getattr(wrapper, "__name__", "")
            role = getattr(wrapper, "_mycelium_required_role", None)
            if role != "reader" or name in _NON_READ_READER_TOOLS:
                continue
            self._funcs[name] = wrapper
            self._specs.append(
                ToolSpec(
                    name=name,
                    description=_description_for(wrapper),
                    input_schema=_json_schema_for(wrapper),
                )
            )

    def tool_specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def has(self, name: str) -> bool:
        return name in self._funcs

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """Invoke a read primitive, retrying once on a transient failure.

        The substrate (vector index / Ollama embed) is known to be slow and to
        occasionally time out; the repo convention is try-once-retry-once. On a
        second failure we raise `SubstrateError` for the loop to surface as a
        gap, never returning a fabricated empty result silently.
        """
        func = self._funcs.get(name)
        if func is None:
            raise SubstrateError(f"unknown read primitive: {name!r}")
        try:
            return func(**arguments)
        except AskCancelled:
            raise
        except Exception:  # noqa: BLE001 — transient substrate/index/Ollama; retry once
            try:
                return func(**arguments)
            except AskCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                raise SubstrateError(f"{name} failed after retry: {exc}") from exc
