"""A scripted model client and a canned substrate for the model-loop tests."""

import types

from mycelium.ask.substrate import SubstrateError, ToolSpec


def _usage(i: int = 10, o: int = 5):
    return types.SimpleNamespace(
        input_tokens=i,
        output_tokens=o,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def _text(t: str):
    return types.SimpleNamespace(type="text", text=t)


def _tool_use(name: str, inp: dict, id: str = "tu"):
    return types.SimpleNamespace(type="tool_use", id=id, name=name, input=inp)


def _message(blocks, stop="tool_use"):
    return types.SimpleNamespace(content=list(blocks), stop_reason=stop, usage=_usage())


def _block_field(block, field: str):
    return block.get(field) if isinstance(block, dict) else getattr(block, field, None)


def _unanswered_tool_use(messages) -> str | None:
    for index, message in enumerate(messages):
        blocks = message.get("content")
        if message.get("role") != "assistant" or not isinstance(blocks, list):
            continue
        following = messages[index + 1] if index + 1 < len(messages) else {}
        answered = {
            result.get("tool_use_id")
            for result in following.get("content") or []
            if following.get("role") == "user"
            and isinstance(result, dict)
            and result.get("type") == "tool_result"
        }
        for block in blocks:
            if _block_field(block, "type") != "tool_use":
                continue
            if _block_field(block, "id") not in answered:
                return _block_field(block, "id")
    return None


class FakeAnthropic:
    """Scripts a sequence of model responses; records each request's kwargs.

    A scripted exception is raised instead of returned, and a request that
    leaves an earlier tool call unanswered fails, as the provider would.
    """

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.messages = self  # so `client.messages.create(...)` lands here

    def with_options(self, **_kw):
        return self

    def create(self, **kwargs):
        messages = kwargs.get("messages") or []
        unanswered = _unanswered_tool_use(messages)
        assert unanswered is None, f"unanswered tool_use id: {unanswered}"
        # `messages` is one list the loop mutates in place, so the snapshot has
        # to be taken here or every recorded call would show the final state.
        self.calls.append({**kwargs, "messages": list(messages)})
        if not self._responses:
            raise AssertionError("FakeAnthropic ran out of scripted responses")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


_MIN_SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}}


class FakeSubstrate:
    """Canned read-primitive results; records calls.

    Each loop's tests bind `tool_names` to the read surface that loop expects.
    A decomposed search answers from the `recon` result.
    """

    tool_names: tuple[str, ...] = ()

    def __init__(self, results: dict | None = None):
        self._results = results or {}
        self.calls: list[tuple[str, dict]] = []
        self._specs = [ToolSpec(n, n, _MIN_SCHEMA) for n in self.tool_names]

    def tool_specs(self):
        return list(self._specs)

    def has(self, name):
        return name in {s.name for s in self._specs}

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        key = "recon" if arguments.get("decompose") else name
        value = self._results.get(key, [])
        if isinstance(value, Exception):
            raise SubstrateError(str(value))
        if callable(value):
            return value(arguments)
        return value
