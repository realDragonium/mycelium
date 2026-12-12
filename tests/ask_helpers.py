"""Builders for tests that drive the ask loop with scripted model turns."""

import model_fakes
from model_fakes import FakeAnthropic
from mycelium.ask import AskConfig, run_ask
from mycelium.product_settings import AskSettings


class FakeSubstrate(model_fakes.FakeSubstrate):
    tool_names = ("search_statements", "search_statements", "get_statements")


def _submit_input(**over):
    data = {
        "answer": "Because the worker retries once on a transient embed failure.",
        "confidence": "high",
        "interpretation": None,
        "gaps": [],
        "provenance": ["s1"],
    }
    data.update(over)
    return data


def _clarify_input(**over):
    data = {
        "question": "Do you mean the staging deploy or the prod deploy?",
        "candidates": [
            {
                "interpretation": "staging deploy",
                "would_pull": "staging env statements",
            },
            {"interpretation": "prod deploy", "would_pull": "prod env statements"},
        ],
        "known_so_far": "Recon found two distinct deploy flows.",
    }
    data.update(over)
    return data


def _run(responses, results=None, *, question="why does it retry?", **config_over):
    client = FakeAnthropic(responses)
    substrate = FakeSubstrate(
        results
        or {
            "recon": [{"id": "stm_1", "text": "retry"}],
            "search_statements": [{"id": "stm_1", "text": "retry"}],
        }
    )
    limits = {
        key: config_over.pop(key)
        for key in tuple(config_over)
        if key in AskSettings.model_fields
    }
    cfg = AskConfig(
        limits=AskSettings(**{"thinking": True, **limits}),
        trace_log_path=None,
        **{"model": "claude-haiku-4-5", **config_over},
    )
    result = run_ask(question, client=client, substrate=substrate, config=cfg)
    return result, client, substrate
