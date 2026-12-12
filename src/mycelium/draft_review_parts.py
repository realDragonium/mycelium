"""The parts a draft is reviewed in: operations that must be judged together."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import JsonValue, TypeAdapter

from . import mentions
from .draft_review_store import Precondition

if TYPE_CHECKING:
    from .server.draft_review import (
        DraftReviewInspection,
        Operation,
        OperationKnowledge,
        RecordKey,
    )

_payload = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True)
class Part:
    """Connected operations reviewed together, with the records they touch."""

    ops: list[dict[str, JsonValue]]
    records: list[Precondition]

    @property
    def refs(self) -> set[str]:
        return {str(op["operation_ref"]) for op in self.ops}


def draft_ops(inspection: DraftReviewInspection) -> list[dict[str, JsonValue]]:
    ops = inspection["draft"].get("ops")
    if not isinstance(ops, list):
        raise ValueError("draft has no operation list")
    return [op for op in ops if isinstance(op, dict)]


def operations(ops: list[dict[str, JsonValue]]) -> list[Operation]:
    return [
        (
            str(op["operation_ref"]),
            str(op["kind"]),
            _payload.validate_python(op["payload"]),
        )
        for op in ops
    ]


def whole(inspection: DraftReviewInspection) -> Part:
    return Part(draft_ops(inspection), list(inspection["knowledge_preconditions"]))


def components(inspection: DraftReviewInspection) -> list[Part]:
    """The draft's operations grouped so that operations naming the same
    record, referring to each other's results (`@seq:index`), or naming an
    entity the draft creates stay together. Records an operation only
    mentions are context for it, not a reason to group."""
    from .server import (
        draft_review,  # local import: server loads draft_review_runs, which loads this
    )

    ops = draft_ops(inspection)
    knowledge = draft_review.operation_knowledge(operations(ops))
    parent = {str(op["operation_ref"]): str(op["operation_ref"]) for op in ops}

    def find(ref: str) -> str:
        while parent[ref] != ref:
            parent[ref] = parent[parent[ref]]
            ref = parent[ref]
        return ref

    for a, b in _ties(ops, knowledge):
        parent[find(a)] = find(b)
    preconditions = {
        (item["kind"], item["id"]): item
        for item in inspection["knowledge_preconditions"]
    }
    groups: dict[str, list[dict[str, JsonValue]]] = {}
    for op in ops:
        groups.setdefault(find(str(op["operation_ref"])), []).append(op)
    parts = []
    for members in groups.values():
        keys: set[RecordKey] = set()
        for op in members:
            item = knowledge[str(op["operation_ref"])]
            keys |= item["targets"] | item["mentioned"]
        parts.append(
            Part(
                members,
                [preconditions[key] for key in sorted(keys) if key in preconditions],
            )
        )
    return parts


def _ties(
    ops: list[dict[str, JsonValue]], knowledge: dict[str, OperationKnowledge]
) -> Iterator[tuple[str, str]]:
    """Pairs of operations that must be reviewed together."""
    owner: dict[RecordKey, str] = {}
    by_seq = {op.get("seq"): str(op["operation_ref"]) for op in ops}
    created: dict[str, str] = {}
    for op in ops:
        ref = str(op["operation_ref"])
        for key in knowledge[ref]["targets"]:
            yield ref, owner.setdefault(key, ref)
        payload = op.get("payload")
        for seq in re.findall(r'"@(\d+):\d+"', json.dumps(payload)):
            if (producer := by_seq.get(int(seq))) is not None:
                yield ref, producer
        name = payload.get("name") if isinstance(payload, dict) else None
        targets = knowledge[ref]["targets"]
        if op.get("kind") == "upsert_entity" and isinstance(name, str):
            if not any(kind == "entity" for kind, _ in targets):
                created[name] = ref
    for op in ops:
        for text in statement_texts([op]):
            for name, creator in created.items():
                if mentions.text_contains_name(text, name):
                    yield str(op["operation_ref"]), creator


def seq(op: dict[str, JsonValue]) -> int:
    seq = op.get("seq")
    return seq if isinstance(seq, int) else 0


def merge(parts: list[Part]) -> Part:
    ops = sorted(
        (op for part in parts for op in part.ops),
        key=seq,
    )
    records = {
        (item["kind"], item["id"]): item for part in parts for item in part.records
    }
    return Part(ops, [records[key] for key in sorted(records)])


def statement_texts(ops: JsonValue) -> list[str]:
    texts: list[str] = []
    for op in ops if isinstance(ops, list) else []:
        payload = op.get("payload") if isinstance(op, dict) else None
        if not isinstance(payload, dict):
            continue
        if isinstance(text := payload.get("text"), str):
            texts.append(text)
        statements = payload.get("statements")
        for item in statements if isinstance(statements, list) else []:
            if isinstance(item, dict) and isinstance(
                item_text := item.get("text"), str
            ):
                texts.append(item_text)
    return texts
