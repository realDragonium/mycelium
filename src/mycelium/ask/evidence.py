"""Run-local references for complete statement records actually supplied to the model."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import count

from pydantic import JsonValue, TypeAdapter

JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
MAX_CONTEXT_CHARS = 20_000


def _dump(value: JsonValue) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def bound_payload(value: JsonValue, limit: int = MAX_CONTEXT_CHARS) -> JsonValue:
    """Omit whole list entries, never cut statement text or a condition tree."""
    size = len(_dump(value))
    if size <= limit:
        return value
    if isinstance(value, list):
        kept: list[JsonValue] = []
        size = len(_dump({"items": [], "omitted_items": len(value)}))
        for item in value:
            size += len(_dump(item)) + (1 if kept else 0)
            if size > limit:
                break
            kept.append(item)
        return {"items": kept, "omitted_items": len(value) - len(kept)}
    if isinstance(value, dict):
        # Only top-level collections contain independently meaningful records.
        lists = {k: list(v) for k, v in value.items() if isinstance(v, list) and v}
        sizes = {k: len(_dump(v)) for k, v in lists.items()}
        omitted: dict[str, int] = {}
        while sizes and size > limit - 100:
            key = max(sizes, key=sizes.__getitem__)
            items = lists[key]
            removed = len(_dump(items.pop())) + (1 if items else 0)
            size -= removed
            omitted[key] = omitted.get(key, 0) + 1
            if items:
                sizes[key] -= removed
            else:
                del sizes[key]
        if size <= limit - 100:
            return {**value, **lists, "omitted_items": {**omitted}}
    return {
        "omitted_items": 1,
        "reason": "record exceeds context budget; narrow retrieval",
    }


def _has_omissions(value: JsonValue) -> bool:
    if isinstance(value, dict):
        return any(_has_omissions(item) for item in value.values())
    return bool(value)


@dataclass
class Evidence:
    by_ref: dict[str, str] = field(default_factory=dict)
    last_ids: set[str] = field(default_factory=set)
    supplied_chars: int = 0
    omitted: bool = False

    @property
    def ids(self) -> set[str]:
        return set(self.by_ref.values())

    def supply(self, value: object) -> str:
        value = JSON.validate_python(value)
        reverse = {sid: ref for ref, sid in self.by_ref.items()}
        numbers = count(max((int(ref[1:]) for ref in self.by_ref), default=0) + 1)

        def annotate(item: JsonValue) -> JsonValue:
            if isinstance(item, list):
                return [annotate(child) for child in item]
            if not isinstance(item, dict):
                return item
            out = {key: annotate(child) for key, child in item.items()}
            sid = item.get("id")
            if (
                isinstance(sid, str)
                and sid.startswith("stm_")
                and isinstance(item.get("text"), str)
            ):
                ref = reverse.get(sid)
                if ref is None:
                    ref = f"s{next(numbers)}"
                    reverse[sid] = ref
                out["ref"] = ref
            return out

        bounded = bound_payload(annotate(value))
        self.last_ids = set()

        def register(item: JsonValue) -> None:
            if isinstance(item, dict):
                for key, value in item.items():
                    if (
                        key.endswith("_truncated")
                        or key in {"truncated", "omitted_items"}
                    ) and _has_omissions(value):
                        self.omitted = True
                sid = item.get("id")
                if (
                    isinstance(sid, str)
                    and sid in reverse
                    and isinstance(item.get("text"), str)
                ):
                    self.by_ref[reverse[sid]] = sid
                    self.last_ids.add(sid)
                for child in item.values():
                    register(child)
            elif isinstance(item, list):
                for child in item:
                    register(child)

        register(bounded)
        sent = _dump(bounded)
        self.supplied_chars += len(sent)
        return sent

    def expand(self, references: list[str]) -> list[str]:
        ids = self.ids
        result: dict[str, None] = {}
        for ref in references:
            # Full statement IDs remain accepted for older injected model clients.
            sid = self.by_ref.get(ref, ref if ref in ids else None)
            if sid is None:
                raise ValueError(f"Unknown statement evidence reference: {ref}")
            result[sid] = None
        return list(result)


_REF = r"s\d+"
_REF_GROUP = re.compile(
    rf"([ \t]*)[(\[][ \t]*({_REF}(?:[ \t]*(?:,|;|and)[ \t]*{_REF})*)[ \t]*[)\]]"
)
_BARE_REF = re.compile(rf"([ \t]*)(?<![\w-]){_REF}(?![\w-])")


def number_refs(
    answer: str, by_ref: Mapping[str, str], provenance: Sequence[str]
) -> str:
    """Rewrite the run-local refs (`s3`) the model left in its prose as the
    numbers the provenance list shows (`[2]`), and drop refs to statements
    the answer does not cite. Only refs this run supplied are touched, so
    ordinary text that happens to look like one stays."""
    position = {sid: index + 1 for index, sid in enumerate(provenance)}

    def cited(refs: list[str]) -> str:
        found = {position.get(by_ref[ref]) for ref in refs}
        numbers = sorted(number for number in found if number is not None)
        return "[" + ", ".join(map(str, numbers)) + "]" if numbers else ""

    def replace(match: re.Match[str], refs: list[str]) -> str:
        if not all(ref in by_ref for ref in refs):
            return match.group(0)
        numbered = cited(refs)
        return match.group(1) + numbered if numbered else ""

    text = _REF_GROUP.sub(
        lambda match: replace(match, re.findall(_REF, match.group(2))), answer
    )
    return _BARE_REF.sub(
        lambda match: replace(match, [match.group(0)[len(match.group(1)) :]]), text
    )
