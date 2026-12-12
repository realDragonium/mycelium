"""An app with auth off, and the drafts, assessments and reviewer that the
draft-review tests share."""

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from mycelium import (
    auth,
    auth_store,
    draft_review_runs,
    drafts_store,
    embed,
    runtime,
    server,
    store,
)
from mycelium.draft_review_store import Assessment, Correction
from settings_helpers import save_model
from settings_helpers import set_review_controls as _set_review_controls


def correction(action: str, **fields: object) -> Correction:
    """A reviewer correction with every field it does not set left null."""
    blank: dict[str, object] = {
        "operation_ref": None,
        "statement": None,
        "text": None,
        "kind": None,
        "description": None,
        "link": None,
        "tool_name": None,
        "payload_json": None,
        "reason": "The reviewer's reason.",
    }
    return Correction.model_validate({"action": action, **blank, **fields})


@contextmanager
def _app(tmp_path, monkeypatch, *, application_enabled=False):
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", "off")
    store.reset_substrate()
    auth_store.reset()
    drafts_store.reset()
    runtime.ctx = None

    monkeypatch.setattr(embed, "embed", lambda text: [0.0] * 768)
    from mycelium.http import create_app

    app = create_app()

    with TestClient(app) as client:
        if application_enabled:
            _set_review_controls(application_enabled=True)
        yield client


def _principal(role="writer"):
    principal = auth.Principal(id=f"{role}-1", name=role, role=role, type="human")
    return auth.current_principal.set(principal)


def _accepted_review(draft_id):
    evidence = server.inspect_draft_review(draft_id)
    return server.record_draft_review(
        draft_id=draft_id,
        outcome="accepted",
        rationale="The operation matches the merged change.",
        draft_revision=evidence["draft_revision"],
        knowledge_preconditions=evidence["knowledge_preconditions"],
    )


def _assessment(label="good", corrections=(), contradictions=()):
    return Assessment(
        label=label,
        rationale="Supported by supplied facts.",
        questions=["What evidence establishes the changed behavior?"]
        if label == "needs_context"
        else [],
        alias_decisions=[],
        corrections=list(corrections),
        contradictions=list(contradictions),
    )


def _set_review_model(model):
    save_model("draft_review", openai_model=model)


@pytest.fixture
def running_app(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_DRAFT_REVIEW_MODE", "off")
    monkeypatch.delenv("MYCELIUM_REVIEWED_APPLY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setattr(draft_review_runs, "RUNNER", lambda context: _assessment())
    with _app(tmp_path, monkeypatch) as client:
        with store.transaction(runtime.auth_db()):
            reviewer = auth.create_user(
                runtime.auth_db(), name="Reviewer", role="writer", type="service"
            )
        _set_review_controls(reviewer_id=reviewer, auto_apply="with_corrections")
        _set_review_model("gpt-fixture")
        yield client, reviewer
        draft_review_runs.wait_all()


def _draft(*, submit=True):
    token = _principal("drafter")
    try:
        queued = server.upsert_entity(
            name="Review subject", description="Supplied fact"
        )
        draft_id = queued["draft_id"]
        current = server.get_draft(draft_id)
        server.set_draft_review_evidence(
            draft_id,
            "The subject exists and its description is Supplied fact.",
            current["revision"],
        )
        if submit:
            server.submit_draft(draft_id)
        return draft_id
    finally:
        auth.current_principal.reset(token)


def _request(draft_id, *, rerun=False):
    token = _principal()
    try:
        return server.request_draft_review(draft_id, rerun)
    finally:
        auth.current_principal.reset(token)


def _result(draft_id):
    draft_review_runs.wait_all()
    return server.get_draft(draft_id)["review_assessment"]


def _supporting_statement():
    token = _principal()
    try:
        result = server.upsert_statement(
            kind="state",
            text="A supporting feature is available.",
            links=[],
            allow_phrasing_violations=True,
        )
        return result["statement_id"]
    finally:
        auth.current_principal.reset(token)


def _automatic():
    _set_review_controls(mode="review-and-apply")
    _set_review_controls(application_enabled=True)
