"""Privileged review controls paired with the shared per-action model selection."""

from __future__ import annotations

import sqlite3
from typing import Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from . import auth, model_settings, prompt_store, store
from .ai import Provider
from .ai.types import CLAUDE_EFFORT, ClaudeEffort, ReasoningEffort
from .draft_review_store import AutoApply, Mode

# Conflict and Unavailable are part of this module's interface; callers catch them.
from .model_settings import Conflict as Conflict
from .model_settings import ProviderAvailability
from .model_settings import Unavailable as Unavailable

SCHEMA = """
CREATE TABLE IF NOT EXISTS draft_review_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    revision INTEGER NOT NULL CHECK(revision > 0),
    body_json TEXT NOT NULL
);
"""


class Controls(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, str_strip_whitespace=True
    )
    mode: Mode = "off"
    reviewer_id: str = Field(default="", max_length=200)
    alias_decisions: bool = False
    #: After the internal reviewer asks a person, the draft-review model
    #: tries to answer from the knowledge base and the draft's evidence.
    answer_questions: bool = False
    #: Under an external agent, a draft the server refuses before review is
    #: rejected with the reason, as under a server model.
    reject_refused: bool = False
    #: What auto-apply applies unattended: only drafts the reviewer
    #: approves without corrections, or also those it corrects.
    auto_apply: AutoApply = "clean"


class ControlSnapshot(Controls):
    revision: int = Field(default=0, ge=0)
    source: Literal["default", "saved"] = "default"


class Settings(Controls):
    provider: Provider = "openai"
    model: str = Field(default="", max_length=200)
    reasoning_effort: ReasoningEffort | None = None
    #: Queue reviews for outside agents (`agent_tasks`) instead of calling
    #: `provider`; the agent that submits a review acts as its reviewer.
    external_agent: bool = False

    @model_validator(mode="after")
    def validate_effort(self) -> Settings:
        if self.provider == "claude" and self.reasoning_effort is not None:
            CLAUDE_EFFORT.validate_python(self.reasoning_effort)
        return self


class Snapshot(Settings):
    revision: int = Field(default=0, ge=0)
    model_revision: int = Field(default=0, ge=0)
    source: Literal["default", "saved"] = "default"


class SaveSettings(Settings):
    revision: int = Field(ge=0)
    model_revision: int = Field(ge=0)


class ReviewerChoice(BaseModel):
    id: str
    name: str
    role: Literal["writer", "admin"]


class SettingsView(Snapshot):
    configuration_error: str | None = None
    model_warning: str | None = None
    can_review: bool
    can_configure: bool
    ready: bool
    issues: list[str]
    providers: list[ProviderAvailability]
    reviewers: list[ReviewerChoice]
    claude_model: str
    openai_model: str
    claude_reasoning_effort: ClaudeEffort | None = None
    openai_reasoning_effort: ReasoningEffort | None = None
    catalog: list[model_settings.CatalogModel]


_Stored = TypeVar("_Stored", bound=Controls)
_stored_body = TypeAdapter(dict[str, JsonValue])


def read_stored(model: type[_Stored], body_json: str) -> _Stored:
    """Validate a body this or an earlier version saved: the controls row, an
    archive's copy of it, or the settings kept with a queued agent task.

    Unattended application used to take mode `review-and-apply` and a separate
    `application_enabled` switch. That mode means applying only beside a switch
    that is exactly true; the switch never changes another mode. A request is
    never read this way, so it cannot carry either."""
    body = _stored_body.validate_json(body_json)
    if body.get("mode") != "auto-apply":
        switch = body.pop("application_enabled", None)
        if body.get("mode") == "review-and-apply":
            body["mode"] = "auto-apply" if switch is True else "review-only"
    return model.model_validate(body)


def load_controls(conn: sqlite3.Connection) -> ControlSnapshot:
    try:
        row = conn.execute(
            "SELECT revision, body_json FROM draft_review_settings WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return ControlSnapshot()
        controls = read_stored(Controls, row["body_json"])
        return ControlSnapshot(
            **controls.model_dump(), revision=row["revision"], source="saved"
        )
    except (sqlite3.Error, ValidationError, RuntimeError):
        raise Unavailable(
            "Saved draft review settings cannot be read; review is disabled."
        ) from None


def store_current_shape(conn: sqlite3.Connection) -> None:
    """Rewrite saved controls an earlier version wrote as this one writes them."""
    row = conn.execute("SELECT body_json FROM draft_review_settings").fetchone()
    if row is None:
        return
    try:
        current = read_stored(Controls, row["body_json"]).model_dump_json()
    except ValidationError:
        return
    if current != row["body_json"]:
        conn.execute("UPDATE draft_review_settings SET body_json = ?", (current,))


def editable_controls(conn: sqlite3.Connection) -> tuple[ControlSnapshot, str | None]:
    try:
        return load_controls(conn), None
    except Unavailable as exc:
        try:
            row = conn.execute(
                "SELECT revision FROM draft_review_settings WHERE singleton = 1"
            ).fetchone()
            return ControlSnapshot(
                revision=row["revision"] if row else 0,
                source="saved" if row else "default",
            ), str(exc)
        except (sqlite3.Error, ValidationError, RuntimeError):
            raise Unavailable("Instance review configuration cannot be read.") from None


def load(conn: sqlite3.Connection | None = None) -> Snapshot:
    try:
        with store.write_lock():
            db = conn if conn is not None else prompt_store.connection()
            controls = load_controls(db)
            model = model_settings.get("draft_review", conn=db)
            return Snapshot(
                **controls.model_dump(exclude={"source"}),
                provider=model.provider,
                model=model.model,
                reasoning_effort=model.reasoning_effort,
                external_agent=model.external_agent,
                model_revision=model.revision,
                source="saved"
                if controls.source == "saved" or model.source == "saved"
                else "default",
            )
    except RuntimeError:
        raise Unavailable(
            "Saved draft review settings cannot be read; review is disabled."
        ) from None


def configuration_issues(settings: Settings) -> list[str]:
    from . import runtime

    if settings.external_agent:
        return []
    issues = []
    if not settings.model:
        issues.append(model_settings.missing_model("draft_review", settings.provider))
    availability = model_settings.provider_availability(settings.provider)
    if availability.reason:
        issues.append(availability.reason)
    principal = auth.resolve_session_user(runtime.auth_db(), settings.reviewer_id)
    if principal is None or not auth.principal_has_real_role(principal, "writer"):
        issues.append("Select an active writer or admin as the reviewer.")
    return issues


def view(principal: auth.Principal) -> SettingsView:
    from . import runtime

    with store.write_lock():
        db = prompt_store.connection()
        controls, controls_error = editable_controls(db)
        model, model_error = model_settings.editable("draft_review", conn=db)
        settings = Snapshot(
            **controls.model_dump(exclude={"source"}),
            provider=model.provider,
            model=model.model,
            reasoning_effort=model.reasoning_effort,
            external_agent=model.external_agent,
            model_revision=model.revision,
            source="saved"
            if controls.source == "saved" or model.source == "saved"
            else "default",
        )
    errors = [error for error in (controls_error, model_error) if error is not None]
    configuration_error = " ".join(errors) or None
    issues = errors + configuration_issues(settings)
    reviewers = []
    if principal.is_admin:
        reviewers = [
            ReviewerChoice(id=row["id"], name=row["name"], role=row["role"])
            for row in auth.list_users(runtime.auth_db())
            if row["status"] == "active" and row["role"] in ("writer", "admin")
        ]
    return SettingsView(
        **settings.model_dump(),
        configuration_error=configuration_error,
        model_warning=model_settings.model_warning(settings.provider, settings.model),
        claude_model=model.claude_model,
        openai_model=model.openai_model,
        claude_reasoning_effort=model.claude_reasoning_effort,
        openai_reasoning_effort=model.openai_reasoning_effort,
        can_review=auth.principal_has_real_role(principal, "writer"),
        can_configure=principal.is_admin,
        ready=not issues,
        issues=issues,
        providers=[
            model_settings.provider_availability("claude"),
            model_settings.provider_availability("openai"),
        ],
        reviewers=reviewers,
        catalog=model_settings.catalog_view(),
    )


def save(request: SaveSettings, principal: auth.Principal) -> Snapshot:
    if not principal.is_admin:
        raise auth.RoleRequired("admin role required")
    model_settings.check_model_id(request.provider, request.model)
    desired = Controls(
        mode=request.mode,
        reviewer_id=request.reviewer_id,
        alias_decisions=request.alias_decisions,
        answer_questions=request.answer_questions,
        reject_refused=request.reject_refused,
        auto_apply=request.auto_apply,
    )
    if "external_agent" not in request.model_fields_set:
        saved, _ = model_settings.editable("draft_review")
        request = request.model_copy(update={"external_agent": saved.external_agent})
    if desired.mode != "off":
        issues = configuration_issues(request)
        if issues:
            raise ValueError(" ".join(issues))
    db = prompt_store.connection()
    # Settings and automatic application share this ordering lock. Both rows
    # commit together, so changing a model cannot partially save review controls.
    with store.write_lock(), prompt_store._writing(db):
        current, controls_error = editable_controls(db)
        if current.revision != request.revision:
            raise Conflict("Review settings changed; reload before saving.")
        models, _ = model_settings.editable("draft_review", conn=db)
        effort = (
            request.reasoning_effort
            if "reasoning_effort" in request.model_fields_set
            else models.effort_for(request.provider)
        )
        claude_effort = (
            (CLAUDE_EFFORT.validate_python(effort) if effort is not None else None)
            if request.provider == "claude"
            else models.claude_reasoning_effort
        )
        model_settings.save_in_transaction(
            db,
            "draft_review",
            model_settings.SaveSelection(
                provider=request.provider,
                external_agent=request.external_agent,
                claude_reasoning_effort=claude_effort,
                openai_reasoning_effort=effort
                if request.provider == "openai"
                else models.openai_reasoning_effort,
                revision=request.model_revision,
                claude_model=request.model
                if request.provider == "claude"
                else models.claude_model,
                openai_model=request.model
                if request.provider == "openai"
                else models.openai_model,
            ),
        )
        unchanged = (
            Controls(**current.model_dump(exclude={"revision", "source"})) == desired
        )
        if controls_error or not unchanged or current.source != "saved":
            db.execute(
                "INSERT INTO draft_review_settings(singleton, revision, body_json) VALUES (1, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET revision = excluded.revision, body_json = excluded.body_json",
                (current.revision + 1, desired.model_dump_json()),
            )
        return load(db)
