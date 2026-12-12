"""Fakes and builders for tests that drive the documentation loop."""

import model_fakes
from model_fakes import _message, _tool_use
from mycelium import guidelines, prompt_store
from mycelium.docgen import DocgenConfig, DocumentWritten
from mycelium.docgen.loop import run_docgen
from mycelium.docgen.tools import EMIT_TOOL, REVIEW_TOOL
from mycelium.product_settings import DocgenSettings


class FakeSubstrate(model_fakes.FakeSubstrate):
    tool_names = (
        "search_statements",
        "search_statements",
        "grep_statements",
        "get_statements",
        "get_entity",
        "discover_facts",
        "list_statement_kinds",
    )


class FakeGapReporter:
    def __init__(self, fail: bool = False):
        self.filed: list[str] = []
        self._fail = fail

    def __call__(self, text: str):
        if self._fail:
            raise RuntimeError("gap store is down")
        self.filed.append(text)
        return {"gap_id": f"gap_{len(self.filed)}"}


#: A statement the fake substrate hands back, so a run has something to cite.
_STATEMENT = {"id": "stm_1", "kind": "capability", "text": "a tenant can enable sso"}


def _substrate(**overrides):
    results = {"recon": [_STATEMENT], "get_statements": [_STATEMENT]}
    results.update(overrides)
    return FakeSubstrate(results)


def _emit(**overrides):
    payload = {
        "title": "Configuring single sign-on",
        "body": "# Configuring single sign-on\n\nDo the thing.\n",
        "statement_ids": ["stm_1"],
        "gaps": [],
    }
    payload.update(overrides)
    return _message([_tool_use(EMIT_TOOL, payload)])


def _review_ok(*, check_exposure: bool = True):
    payload = {"conformance": {"status": "pass", "findings": []}}
    if check_exposure:
        payload["exposure"] = {"status": "pass", "findings": []}
    return _message(
        [
            _tool_use(
                REVIEW_TOOL,
                payload,
            )
        ]
    )


def _save_set(conn, set_name: str, slots: dict[str, str]) -> None:
    for slot, text in slots.items():
        prompt_store.save(
            conn, type=guidelines.TYPE, name=f"{set_name}/{slot}", text=text
        )


def _config(**overrides) -> DocgenConfig:
    limits = {
        key: overrides.pop(key)
        for key in tuple(overrides)
        if key in DocgenSettings.model_fields
    }
    return DocgenConfig(
        trace_log_path=None,
        limits=DocgenSettings(**{"thinking": False, **limits}),
        **{"model": "claude-sonnet-4-6", **overrides},
    )


def _run(client, substrate=None, report_gap=None, config=None, **kwargs):
    return run_docgen(
        kwargs.pop("prompt", "how do I configure single sign-on"),
        client=client,
        substrate=substrate if substrate is not None else _substrate(),
        report_gap=report_gap if report_gap is not None else FakeGapReporter(),
        config=config or _config(),
        **kwargs,
    )


def _profile(maintenance: str | None, audience: str | None = None) -> None:
    slots = {"guidance": "Plain words.", "how-to": "Numbered steps."}
    if maintenance is not None:
        slots["maintenance"] = maintenance
    if audience is not None:
        slots["audience"] = audience
    _save_set(prompt_store.connection(), "public", slots)


def written_document(**overrides: object) -> DocumentWritten:
    return DocumentWritten.model_validate(
        {
            "slug": "how-to-x",
            "title": "How to X",
            "body": "# How to X\n\nDo the thing.\n",
            "guideline_set": "",
            "document_type": "",
            "statement_ids": ["stm_1"],
            "review": {
                "exposure": {"status": "pass"},
                "conformance": {"status": "pass"},
                "attempts": 1,
                "passed": True,
            },
            **overrides,
        }
    )
