"""Domain reads the agent loops may call directly on the registered server."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import JsonValue, create_model

from .events import AskCancelled

# Reader access also covers instance configuration and some writes. Only
# knowledge reads belong in the model's context.
_DOMAIN_READS = frozenset(
    {
        "discover_facts",
        "find_duplicates",
        "find_entity_duplicates",
        "find_statement_connections",
        "get_entity",
        "get_mention_candidates",
        "get_statements",
        "grep_statements",
        "list_entities",
        "list_entity_link_types",
        "list_link_type_aliases",
        "list_link_types",
        "list_statement_kinds",
        "list_statements",
        "retrieve_context",
        "search_entities",
        "search_statements",
    }
)

#: Injected by @draft_listing_tool; not a real read
#: parameter, so it's hidden from the inner model.
_HIDDEN_PARAMS = frozenset({"draft_id"})


@dataclass(frozen=True)
class ToolSpec:
    """A domain read in the model's tool format."""

    name: str
    description: str
    input_schema: dict[str, JsonValue]


class SubstrateReader(Protocol):
    """The seam the loop depends on."""

    def has(self, name: str) -> bool: ...

    def tool_specs(self) -> list[ToolSpec]: ...

    def call(self, name: str, arguments: dict[str, Any]) -> Any: ...


class SubstrateError(RuntimeError):
    """A substrate read failed twice (after one retry). The loop renders this
    as an error tool_result rather than throwing to the caller."""


def _json_schema_for(func: Callable[..., Any]) -> dict[str, JsonValue]:
    """Build a JSON Schema for a primitive's parameters from its signature.

    Mirrors how `http/tool_routes.py` derives a pydantic body model from the same
    signature, then emits JSON Schema for the Anthropic tool definition.
    """
    sig = inspect.signature(func)
    hints = inspect.get_annotations(func, eval_str=True)

    fields: dict[str, tuple[Any, Any]] = {}
    for name, param in sig.parameters.items():
        if name in _HIDDEN_PARAMS:
            continue
        annotation = hints[name]
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[name] = (annotation, default)

    # pydantic's overloads can't tell **fields apart from its __config__-style
    # keywords, so no overload matches a plain field mapping.
    model = create_model(func.__name__ + "Args", **fields)  # type: ignore[call-overload]
    schema: dict[str, JsonValue] = model.model_json_schema()
    schema.pop("title", None)
    schema["type"] = "object"
    return schema


def _description_for(func: Callable[..., Any]) -> str:
    doc = inspect.getdoc(func) or f"Read primitive `{func.__name__}`."
    # Keep tool descriptions compact — the inner model has the whole set.
    return doc.strip()[:1500]


reading_evidence = ContextVar("reading_evidence", default=False)


class InProcessSubstrate:
    def __init__(self) -> None:
        from ..server.registry import TOOLS, gate_of  # server imports the loops

        self._funcs = {
            tool.__name__: tool
            for tool in TOOLS
            if tool.__name__ in _DOMAIN_READS and gate_of(tool).role == "reader"
        }

    def tool_specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(name, _description_for(tool), _json_schema_for(tool))
            for name, tool in self._funcs.items()
        ]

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
        token = reading_evidence.set(True)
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
        finally:
            reading_evidence.reset(token)
