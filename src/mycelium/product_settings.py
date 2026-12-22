"""Validated, independently revisioned product settings in the prompts database."""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from . import (
    admission,
    auth,
    github_connections,
    github_credentials,
    guidelines,
    model_settings,
    prompt_store,
    site_settings,
    store,
)
from .ai import Provider
from .github_connections import Connection as GitHubConnection
from .model_settings import Conflict, Unavailable

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .docgen.github_destination import GitHubConfig

SCHEMA = """
CREATE TABLE IF NOT EXISTS product_settings (
    section TEXT PRIMARY KEY,
    revision INTEGER NOT NULL CHECK(revision > 0),
    body_json TEXT NOT NULL
);
"""


class SettingsModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        str_strip_whitespace=True,
        allow_inf_nan=False,
    )


class RequestLimits(SettingsModel):
    #: max_tokens per model turn, including thinking where supported.
    max_tokens: int = Field(default=8000, gt=0)
    #: Provider retries cover 429/5xx/connection with exponential backoff;
    #: this raises the provider's default 2 for the slow-substrate environment.
    max_retries: int = Field(default=4, ge=0)
    #: Per-model-call timeout, seconds. Kept under the whole-run wall clock so
    #: a single hung call can't blow the whole budget.
    request_timeout_s: float = Field(default=120.0, gt=0)


class LoopLimits(RequestLimits):
    #: Hard ceiling on substrate operations per run, including opening reads.
    op_cap: int = Field(default=150, gt=0)
    #: Whole-run wall-clock budget, seconds.
    wall_clock_s: float = Field(default=1200.0, gt=0)
    #: Adaptive thinking in the loop, where the model supports it.
    thinking: bool = True


class AskSettings(LoopLimits):
    kind: Literal["ask"] = "ask"
    #: Recon counts toward the substrate operation cap.
    op_cap: int = Field(default=25, gt=0)
    #: On exhaustion, return a low-confidence partial answer rather than throw.
    #: Transports without keepalive can drop calls that exceed their idle
    #: window; callers with a tight window can select the quick depth ceilings.
    wall_clock_s: float = Field(default=90.0, gt=0)
    request_timeout_s: float = Field(default=75.0, gt=0)
    #: Adaptive thinking in the retrieval loop. Default OFF: with thinking on,
    #: each retrieval turn spent ~2x as long thinking and the run still blew the
    #: wall-clock budget; off, the same question finishes cleanly and faster.
    #: Haiku does not support adaptive thinking. Enable in AI settings on a
    #: model that supports it.
    thinking: bool = False
    #: The loop re-sends a growing conversation every turn. Prompt caching
    #: reuses the static prefix (tools + system) and prior conversation on
    #: turns 2..N, reducing latency and cost. Can be disabled for A/B runs.
    cache: bool = True
    #: Per-part limit for the opening recon search, which decomposes the question.
    recon_k: int = Field(default=8, gt=0)


class IngestSettings(LoopLimits):
    kind: Literal["ingest"] = "ingest"
    #: Adaptive thinking plus a full emit_draft outgrew 8000 in most drafts.
    max_tokens: int = Field(default=32000, gt=0)
    #: Vocab fetch and every reconcile read count toward this cap. Ingest
    #: reconciles per candidate, so it needs more reads than ask.
    op_cap: int = Field(default=50, gt=0)
    #: Whole run, final emit included: reading stops early enough to leave it
    #: a third. Exhaustion forces an emit (or NothingToIngest) rather than
    #: throwing. The former 120 s left only one or two reading turns.
    wall_clock_s: float = Field(default=300.0, gt=0)
    request_timeout_s: float = Field(default=90.0, gt=0)
    #: Longer input is head-truncated and a gap recorded, never silently lost.
    max_input_chars: int = Field(default=20000, gt=0)


class DocgenSettings(LoopLimits):
    kind: Literal["docgen"] = "docgen"
    #: A run holds a shared model-loop slot for its whole life, so this also
    #: bounds how long it can keep that slot from ask and ingest.
    wall_clock_s: float = Field(default=900.0, gt=0)
    #: A document body is the largest single output of these loops, and
    #: adaptive thinking shares the budget. Both together outgrew 12000.
    max_tokens: int = Field(default=32000, gt=0)
    #: Enforced at the door by request_documentation, which refuses rather
    #: than truncates: silently dropping the tail of a person's prompt would
    #: generate the wrong document instead of an error they can act on.
    max_prompt_chars: int = Field(default=2000, gt=0)
    #: Per-part limit of the opening decomposed search_statements map. Wider
    #: than ask's recon because a document covers a topic, not a question.
    recon_k: int = Field(default=30, gt=0)
    #: Server starts that admit an interrupted run again, after the first,
    #: before it fails instead.
    restart_retries: int = Field(default=2, ge=0)


class ReviewSettings(RequestLimits):
    kind: Literal["draft_review"] = "draft_review"
    max_tokens: int = Field(default=6000, gt=0)
    max_retries: int = Field(default=0, ge=0)
    request_timeout_s: float = Field(default=90.0, gt=0)
    #: Most tokens one draft's review may use, estimated before any model
    #: call from its parts' context and max_tokens; a larger draft is
    #: refused. 0 sets no cap.
    max_draft_tokens: int = Field(default=300_000, ge=0)
    #: Further AI answers after the reviewer asks again, before its
    #: questions wait for a person.
    answer_retries: int = Field(default=2, ge=0)
    #: Automatic reviews again after refreshed alias suggestions, before
    #: the draft waits for a person to start its review again.
    refresh_reviews: int = Field(default=2, ge=0)
    #: Automatic reviews again after a failed review, the immediate second
    #: attempt included, before the draft stops until it changes or an admin
    #: retries it.
    failure_retries: int = Field(default=2, ge=0)


class AliasDiscoverySettings(RequestLimits):
    kind: Literal["alias_discovery"] = "alias_discovery"
    max_tokens: int = Field(default=6000, gt=0)
    max_retries: int = Field(default=0, ge=0)
    request_timeout_s: float = Field(default=90.0, gt=0)
    max_input_chars: int = Field(default=100000, gt=0)


class AudienceLabellingSettings(RequestLimits):
    kind: Literal["audience_labelling"] = "audience_labelling"
    #: Label new and changed statements in the background. A backfill runs
    #: either way, since an admin starts it.
    automatic: bool = True
    #: An AI grant that would newly show a statement to an external audience
    #: waits for a curator. Off applies it at once.
    confirm_external_grants: bool = True
    #: Have a second AI review grants waiting for external confirmation.
    ai_grant_review: bool = False
    #: Have the same AI decide curator labels whose statement text changed
    #: since, and confirmed grants an edit's relabel kept in force.
    ai_label_decisions: bool = False
    #: Pending grants one review sample draws per external audience.
    sample_size: int = Field(default=50, gt=0, le=500)
    #: Below this sample precision the review suggests relabelling instead
    #: of accepting the rest.
    min_sample_precision_percent: int = Field(default=90, ge=0, le=100)
    batch_size: int = Field(default=25, gt=0, le=100)
    #: Further AI decisions on an item after one failed, before it stops
    #: until its statement or label changes or a person retries it.
    decision_retries: int = Field(default=2, ge=0)
    max_tokens: int = Field(default=6000, gt=0)
    max_retries: int = Field(default=2, ge=0)
    request_timeout_s: float = Field(default=90.0, gt=0)


class DocumentationPlanningSettings(RequestLimits):
    kind: Literal["documentation_planning"] = "documentation_planning"
    max_tokens: int = Field(default=12000, gt=0)
    max_retries: int = Field(default=2, ge=0)
    request_timeout_s: float = Field(default=300.0, gt=0)
    #: Concepts the overview lists, most visible statements first.
    max_entities: int = Field(default=150, gt=0, le=1000)
    #: Capability statements the overview quotes, the most linked first.
    max_capabilities: int = Field(default=150, ge=0, le=1000)
    max_items: int = Field(default=15, gt=0, le=50)
    #: Statements no document of the profile cites that one plan is asked to
    #: place, those no plan was offered yet first.
    max_uncovered: int = Field(default=40, ge=0, le=500)
    #: A concept with this many visible statements and no document of the
    #: profile shows in the coverage view.
    coverage_min_statements: int = Field(default=10, gt=0)
    #: Newly visible statements since the last plan before re-planning is
    #: hinted, and statements no document cites and no plan was offered
    #: before a profile with automatic planning plans by itself.
    replan_hint_statements: int = Field(default=25, gt=0)
    #: Items one batch approval may start; each is a documentation run.
    approve_batch: int = Field(default=2, gt=0, le=10)
    #: Planning calls one plan may make while statements no plan was offered
    #: remain, each offered the next batch of them and keeping up to
    #: `max_items`.
    max_calls: int = Field(default=1, gt=0, le=5)
    #: Failed automatic plans retried for profiles whose recovery is `ai`.
    plan_retries: int = Field(default=2, ge=0)
    #: Failed plan reviews retried for profiles whose recovery is `ai`.
    plan_review_retries: int = Field(default=2, ge=0)
    #: Plan items retried after their run could not start under `ai` recovery.
    item_start_retries: int = Field(default=2, ge=0)


class DocumentationMaintenanceSettings(SettingsModel):
    """Guard rails for profiles whose out-of-date documents revise themselves."""

    kind: Literal["documentation_maintenance"] = "documentation_maintenance"
    #: Minutes without a further change to a document's cited statements
    #: before it is revised, so a burst of edits causes one revision.
    quiet_minutes: int = Field(default=30, ge=0)
    #: Automatic revisions one profile may start in any 24 hours.
    revisions_per_day: int = Field(default=5, ge=0)
    #: Runs that wrote nothing retried for profiles whose recovery is `ai`.
    run_retries: int = Field(default=2, ge=0)
    #: Automatic revisions retried after their run could not start under `ai` recovery.
    revision_start_retries: int = Field(default=2, ge=0)
    #: Failed automatic publications retried under `ai` recovery.
    delivery_retries: int = Field(default=2, ge=0)


class ConnectSettings(LoopLimits):
    kind: Literal["connect"] = "connect"
    #: Most statements one connect run takes; each run is one draft.
    batch_size: int = Field(default=5, gt=0, le=25)
    #: Most tokens one run may use, cache reads included; 0 sets no cap.
    max_run_tokens: int = Field(default=2_000_000, ge=0)
    max_tokens: int = Field(default=32000, gt=0)
    op_cap: int = Field(default=60, gt=0)
    wall_clock_s: float = Field(default=300.0, gt=0)
    request_timeout_s: float = Field(default=120.0, gt=0)
    #: The AI curation pass works these lists in the background on the
    #: connect model while Connecting statements runs on a server model.
    #: Run the connect pass on the next statements to connect.
    connect_automatically: bool = False
    #: Decide duplicate statement and concept candidates.
    decide_duplicates: bool = False
    #: Describe concepts that have no description.
    describe_concepts: bool = False
    #: Act on rephrase gaps and on gaps about a draft.
    act_on_gaps: bool = False
    #: Further connect runs on a statement after one failed to look at it,
    #: before it stops until its text changes or a person retries it.
    connect_retries: int = Field(default=2, ge=0)
    #: Further curation proposals in one chain of rejected drafts, before
    #: the next gap about a rejected draft is left for a person.
    follow_up_retries: int = Field(default=2, ge=0)
    #: Further offers of a curation item after it was skipped or its claim
    #: ran out, before it stops until it changes or an admin retries it.
    skip_retries: int = Field(default=2, ge=0)

    @property
    def automatic(self) -> bool:
        return (
            self.connect_automatically
            or self.decide_duplicates
            or self.describe_concepts
            or self.act_on_gaps
        )


class AutomationSettings(SettingsModel):
    """Bounds on work the server hands out or repeats by itself."""

    kind: Literal["automation"] = "automation"
    #: Further claims of an agent task after a claim ran out or an agent
    #: gave it back, before the task fails.
    task_release_retries: int = Field(default=2, ge=0)
    #: Further submissions after one was refused, for agent tasks whose
    #: internal run makes one model call and so has no retry count of its own.
    task_refusal_retries: int = Field(default=2, ge=0)
    #: Further mention recomputes of a queued change after one failed, before
    #: the worker skips it until an admin retries it.
    mention_retries: int = Field(default=2, ge=0)
    #: Further embeddings of a statement or name after one failed while
    #: others embedded, before it is skipped until its text changes or an
    #: admin retries it.
    embedding_retries: int = Field(default=2, ge=0)


class ConcurrencySettings(SettingsModel):
    kind: Literal["concurrency"] = "concurrency"
    model_loops: int = Field(default=2, gt=0)
    documentation_runs: int = Field(default=2, gt=0)


class MediaSettings(SettingsModel):
    """Limits and freshness for screenshots and recordings."""

    kind: Literal["media"] = "media"
    image_max_bytes: int = Field(default=5 * 1024 * 1024, gt=0, le=50 * 1024 * 1024)
    video_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0, le=200 * 1024 * 1024)
    #: Media captured or replaced longer ago than this is flagged as old.
    stale_after_days: int = Field(default=365, gt=0)
    #: The product version media should show. Media captured against another
    #: version is flagged; empty turns the check off.
    product_version: str = Field(default="", max_length=100)


SetupStep = Literal["credentials", "models", "audiences", "profile", "github", "review"]


class SetupSettings(SettingsModel):
    kind: Literal["setup"] = "setup"
    #: Checklist steps an admin set aside (see `setup_checklist`).
    dismissed: tuple[SetupStep, ...] = Field(default=(), strict=False)


class DestinationSettings(SettingsModel):
    name: str = Field(min_length=1, max_length=200)
    path_template: str = Field(min_length=1, max_length=1000)
    owner: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=200)
    base_branch: str = Field(min_length=1, max_length=200)
    binding: str = Field(min_length=1, max_length=200)

    def destination(self, conn: sqlite3.Connection | None = None) -> GitHubConfig:
        from .docgen.github_destination import GitHubConfig

        credential = github_credentials.documentation_credential(
            self.binding, self.owner, self.repo, conn
        )
        return GitHubConfig(
            name=self.name,
            path_template=self.path_template,
            owner=self.owner,
            repo=self.repo,
            base_branch=self.base_branch,
            host=credential.host,
            token_env=credential.token_env,
            connection=credential.connection,
        )

    @model_validator(mode="after")
    def validate_coordinates(self) -> DestinationSettings:
        from .docgen.destinations import DestinationError, _validate_path_template
        from .docgen.github_destination import validate_repository

        try:
            _validate_path_template(self.name, self.path_template)
            validate_repository(self.name, self.owner, self.repo, self.base_branch)
        except DestinationError:
            raise ValueError(
                "Destination repository, branch, or path template is invalid."
            ) from None
        return self


class DocumentationSettings(SettingsModel):
    kind: Literal["documentation"] = "documentation"
    guideline_set: str = Field(default="kb-authoring", min_length=1, max_length=200)
    destinations: tuple[DestinationSettings, ...] = Field(default=(), strict=False)

    @model_validator(mode="after")
    def unique_names(self) -> DocumentationSettings:
        if len({item.name for item in self.destinations}) != len(self.destinations):
            raise ValueError("Destination names must be unique.")
        return self


ModelId = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class ModelCatalogSettings(SettingsModel):
    """The models an admin made selectable, per provider, in their order.
    Every model choice picks from these."""

    kind: Literal["model_catalog"] = "model_catalog"
    claude: tuple[ModelId, ...] = Field(default=(), strict=False)
    openai: tuple[ModelId, ...] = Field(default=(), strict=False)

    def models(self, provider: Provider) -> tuple[str, ...]:
        return self.claude if provider == "claude" else self.openai

    @model_validator(mode="after")
    def validate_models(self) -> ModelCatalogSettings:
        for provider in model_settings.PROVIDERS:
            models = self.models(provider)
            if len(set(models)) != len(models):
                raise ValueError("A provider lists a model more than once.")
            for model in models:
                model_settings.check_model_id(provider, model)
        return self


Section = Literal[
    "ask",
    "ingest",
    "docgen",
    "draft_review",
    "alias_discovery",
    "audience_labelling",
    "documentation_planning",
    "documentation_maintenance",
    "connect",
    "automation",
    "concurrency",
    "documentation",
    "setup",
    "media",
    "model_catalog",
]
Body = Annotated[
    AskSettings
    | IngestSettings
    | DocgenSettings
    | ReviewSettings
    | AliasDiscoverySettings
    | AudienceLabellingSettings
    | DocumentationPlanningSettings
    | DocumentationMaintenanceSettings
    | ConnectSettings
    | AutomationSettings
    | ConcurrencySettings
    | DocumentationSettings
    | SetupSettings
    | MediaSettings
    | ModelCatalogSettings,
    Field(discriminator="kind"),
]
BODY: TypeAdapter[Body] = TypeAdapter(Body)
DEFAULTS: tuple[Body, ...] = (
    AskSettings(),
    IngestSettings(),
    DocgenSettings(),
    ReviewSettings(),
    AliasDiscoverySettings(),
    AudienceLabellingSettings(),
    DocumentationPlanningSettings(),
    DocumentationMaintenanceSettings(),
    ConnectSettings(),
    AutomationSettings(),
    ConcurrencySettings(),
    DocumentationSettings(),
    SetupSettings(),
    MediaSettings(),
    ModelCatalogSettings(),
)


class InvalidLegacySettings(SettingsModel):
    """A section an instance older than saved settings could not import from
    its environment. It stays disabled, and is archived as such, until an
    admin saves the section."""

    kind: Section
    invalid_legacy_configuration: Literal[True]

    @field_validator("invalid_legacy_configuration", mode="before")
    @classmethod
    def require_true(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("Invalid legacy configuration marker must be true.")
        return True


ArchivedBody = Body | InvalidLegacySettings
ARCHIVED_BODY: TypeAdapter[ArchivedBody] = TypeAdapter(ArchivedBody)


class Snapshot(SettingsModel):
    revision: int = Field(ge=0)
    settings: Body
    configuration_error: str | None = None


class SaveSettings(SettingsModel):
    revision: int = Field(ge=0)
    settings: Body


class SettingsView(SettingsModel):
    can_configure: bool
    sections: list[Snapshot]
    github_bindings: list[github_credentials.Choice]
    github_configuration_error: str | None = None
    guideline_sets: list[str]


T = TypeVar(
    "T",
    bound=AskSettings
    | IngestSettings
    | DocgenSettings
    | ReviewSettings
    | AliasDiscoverySettings
    | AudienceLabellingSettings
    | DocumentationPlanningSettings
    | DocumentationMaintenanceSettings
    | ConnectSettings
    | AutomationSettings
    | ConcurrencySettings
    | DocumentationSettings
    | SetupSettings
    | MediaSettings
    | ModelCatalogSettings,
)


def get(model: type[T], *, conn: sqlite3.Connection | None = None) -> T:
    default = model()
    if not prompt_store.is_configured() and conn is None:
        return default
    db = conn if conn is not None else prompt_store.connection()
    try:
        section = default.kind
        row = db.execute(
            "SELECT body_json FROM product_settings WHERE section = ?", (section,)
        ).fetchone()
        if row is None:
            return default
        loaded = BODY.validate_json(row["body_json"])
        if not isinstance(loaded, model):
            raise ValueError("Product settings section mismatch.")
        return loaded
    except (sqlite3.Error, ValidationError, RuntimeError, ValueError):
        raise Unavailable(
            "Saved product settings cannot be read; the action is disabled."
        ) from None


def editable(default: Body, conn: sqlite3.Connection) -> Snapshot:
    row = conn.execute(
        "SELECT revision, body_json FROM product_settings WHERE section = ?",
        (default.kind,),
    ).fetchone()
    try:
        body = BODY.validate_json(row["body_json"]) if row else default
        if body.kind != default.kind:
            raise ValueError("section mismatch")
        return Snapshot(revision=row["revision"] if row else 0, settings=body)
    except (ValidationError, RuntimeError, ValueError):
        return Snapshot(
            revision=row["revision"] if row else 0,
            settings=default,
            configuration_error="Saved settings are invalid. Save valid settings to enable this action.",
        )


def view(principal: auth.Principal) -> SettingsView:
    binding_error = None
    try:
        bindings = github_credentials.choices()
    except Unavailable as exc:
        bindings = []
        binding_error = str(exc)
    try:
        db = prompt_store.connection()
        return SettingsView(
            can_configure=principal.is_admin,
            sections=[editable(default, db) for default in DEFAULTS],
            github_bindings=bindings,
            github_configuration_error=binding_error,
            guideline_sets=sorted(guidelines.catalogue(db)),
        )
    except (sqlite3.Error, RuntimeError):
        raise Unavailable("Instance product configuration cannot be read.") from None


def save(request: SaveSettings, principal: auth.Principal) -> Snapshot:
    if not principal.is_admin:
        raise auth.RoleRequired("admin role required")
    validate_secrets(request.settings)
    db = prompt_store.connection()
    with store.write_lock(), prompt_store._writing(db):
        current = editable(request.settings, db)
        if current.revision != request.revision:
            raise Conflict("Settings changed; reload before saving.")
        # Keeping a default no profile has yet is allowed: a fresh instance
        # starts with one, and has no profile until someone creates it.
        saved = editable(DocumentationSettings(), db).settings
        saved_default = (
            saved.guideline_set if isinstance(saved, DocumentationSettings) else None
        )
        if (
            isinstance(request.settings, DocumentationSettings)
            and request.settings.guideline_set != saved_default
            and request.settings.guideline_set not in guidelines.catalogue(db)
        ):
            raise ValueError("Choose an existing guideline set for documentation.")
        if isinstance(request.settings, ModelCatalogSettings) and isinstance(
            current.settings, ModelCatalogSettings
        ):
            for provider in model_settings.PROVIDERS:
                model_settings.refuse_removing_used(
                    db,
                    provider,
                    set(current.settings.models(provider))
                    - set(request.settings.models(provider)),
                )
        if (
            current.settings == request.settings
            and current.revision
            and not current.configuration_error
        ):
            return current
        db.execute(
            "INSERT INTO product_settings VALUES (?, ?, ?) ON CONFLICT(section) DO UPDATE SET revision = excluded.revision, body_json = excluded.body_json",
            (
                request.settings.kind,
                current.revision + 1,
                request.settings.model_dump_json(),
            ),
        )
        result = Snapshot(revision=current.revision + 1, settings=request.settings)
    if isinstance(request.settings, ConcurrencySettings):
        admission._model_loop_budget().changed()
    return result


def validate_secrets(settings: Body, *, conn: sqlite3.Connection | None = None) -> None:
    if not isinstance(settings, DocumentationSettings) or not settings.destinations:
        return
    bindings = github_credentials.load(conn)
    for item in settings.destinations:
        github_credentials.documentation_credential(
            item.binding, item.owner, item.repo, conn
        )
    credentials = [
        os.environ.get(binding.token_env, "") for binding in bindings.values()
    ]
    if any(secret and secret in settings.model_dump_json() for secret in credentials):
        raise ValueError(
            "Configuration contains a credential. Use credential variable names only."
        )


class ArchivedSection(SettingsModel):
    revision: int = Field(gt=0)
    settings: ArchivedBody
    configuration_error: None = None


class Archive(SettingsModel):
    sites: site_settings.Settings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sections: list[ArchivedSection]
    github_bindings: dict[str, github_credentials.Binding]
    github_connections: dict[str, GitHubConnection] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def validate_sections(self) -> Archive:
        kinds = [item.settings.kind for item in self.sections]
        if len(set(kinds)) != len(kinds):
            raise ValueError("Archive repeats a product settings section.")
        return self


def archive(conn: sqlite3.Connection) -> Archive:
    sections = []
    for row in conn.execute(
        "SELECT section, revision, body_json FROM product_settings ORDER BY section"
    ):
        settings = ARCHIVED_BODY.validate_json(row["body_json"])
        if settings.kind != row["section"]:
            raise ValueError(
                "Saved product settings section does not match its content."
            )
        sections.append(ArchivedSection(revision=row["revision"], settings=settings))
    bindings = {
        row["name"]: github_credentials.Binding.model_validate_json(row["body_json"])
        for row in conn.execute(
            "SELECT name, body_json FROM github_credential_bindings"
        )
    }
    sites = (
        site_settings.read(conn)
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_destinations'"
        ).fetchone()
        else None
    )
    return Archive(
        sites=sites if sites and sites.revision else None,
        sections=sections,
        github_bindings=bindings,
        github_connections=github_connections.load(conn),
    )


def restore(conn: sqlite3.Connection, archived: Archive) -> None:
    if archived.sites is not None:
        site_settings.write(conn, archived.sites)
    for name, connection in archived.github_connections.items():
        if name != connection.name:
            raise ValueError("Invalid archived GitHub connection reference.")
        conn.execute(
            "INSERT INTO github_app_connections VALUES (?, ?)",
            (name, connection.model_copy(update={"enabled": False}).model_dump_json()),
        )
    for name, binding in archived.github_bindings.items():
        conn.execute(
            "INSERT INTO github_credential_bindings VALUES (?, ?)",
            (name, binding.model_dump_json()),
        )
    for section in archived.sections:
        settings, revision = section.settings, section.revision
        if isinstance(settings, ConnectSettings) and settings.connect_automatically:
            # A restored copy starts no connect pass, and so no draft the
            # reviewer could apply, until an admin switches it on again.
            settings = settings.model_copy(update={"connect_automatically": False})
            revision += 1
        conn.execute(
            "INSERT INTO product_settings VALUES (?, ?, ?)",
            (settings.kind, revision, settings.model_dump_json()),
        )
