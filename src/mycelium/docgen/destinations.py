"""Configured delivery destinations for generated documents.

A destination is a reviewable place a generated document can be submitted to.
Administrators configure repositories, branches, and path templates in saved
settings.

The generic configuration carries destination-specific settings without
interpreting them. Each implementation validates and uses its own settings.
"""

from __future__ import annotations

import json
import sqlite3
import string
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from .. import quarantine
from .schema import PullRequestState


class DestinationError(RuntimeError):
    """Raised for config or delivery failures. Messages are ALWAYS pre-scrubbed."""


_ALLOWED_FIELDS = frozenset({"slug", "guideline_set", "document_type"})


@dataclass(frozen=True)
class DestinationConfig:
    name: str
    type: str
    path_template: str
    settings: object


@dataclass(frozen=True)
class MediaFile:
    """An image or recording the document places as `media:<id>`, to publish
    beside it."""

    id: str
    version: int
    extension: str
    data: bytes


@dataclass(frozen=True)
class DeliveryDocument:
    id: str
    slug: str
    title: str
    body: str
    guideline_set: str
    document_type: str
    statement_ids: tuple[str, ...]
    delivered_path: str | None = None
    media: tuple[MediaFile, ...] = ()


@dataclass(frozen=True)
class Delivery:
    destination: str
    path: str
    reference: str
    content_revision: str
    pull_request_number: int | None = None

    def serialize(self) -> dict[str, str | int | None]:
        return {
            "destination": self.destination,
            "path": self.path,
            "reference": self.reference,
            "content_revision": self.content_revision,
            "pull_request_number": self.pull_request_number,
        }


def load_destinations() -> dict[str, DestinationConfig]:
    from .. import product_settings

    settings = product_settings.get(product_settings.DocumentationSettings)
    return {item.name: item.destination() for item in settings.destinations}


def render_path(config: DestinationConfig, document: DeliveryDocument) -> str:
    try:
        path = config.path_template.format(
            slug=document.slug,
            guideline_set=document.guideline_set,
            document_type=document.document_type,
        )
    except (KeyError, ValueError) as exc:
        raise DestinationError(
            f"destination {config.name!r} could not render its path template: {exc}"
        ) from None
    _validate_rendered_path(config.name, path)
    return path


def deliver_document(
    config: DestinationConfig,
    document: DeliveryDocument,
    env: Mapping[str, str] | None = None,
) -> Delivery:
    if quarantine.active():
        raise DestinationError(
            "Publishing is off: this server runs in quarantine, so nothing is "
            "sent to GitHub."
        )
    from . import github_destination  # local import: it imports this module

    _require_github(config)
    return github_destination.deliver(config, document, env)


def destination_coordinates(config: DestinationConfig) -> dict[str, str]:
    from . import github_destination  # local import: it imports this module

    _require_github(config)
    return github_destination.coordinates(config)


def pull_request_state(
    config: DestinationConfig, number: int, env: Mapping[str, str] | None = None
) -> PullRequestState:
    from . import github_destination  # local import: it imports this module

    _require_github(config)
    return github_destination.pull_request_state(config, number, env)


def _require_github(config: DestinationConfig) -> None:
    if config.type != "github":
        raise DestinationError(f"destination {config.name!r} has an unsupported type")


def _validate_github(config: DestinationConfig) -> None:
    """Refuse a destination whose GitHub settings do not parse."""
    from . import github_destination  # local import: it imports this module

    _require_github(config)
    github_destination.parse_config(config)


def _validate_path_template(name: str, template: str) -> None:
    _validate_rendered_path(name, template)
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise DestinationError(
            f"destination {name!r} has an invalid 'path_template' value: {exc}"
        ) from None
    for _, field, format_spec, conversion in parts:
        if field is not None and field not in _ALLOWED_FIELDS:
            raise DestinationError(
                f"destination {name!r} has an invalid 'path_template' value "
                "(unknown field)"
            )
        if format_spec or conversion:
            raise DestinationError(
                f"destination {name!r} has an invalid 'path_template' value "
                "(format specifications and conversions are not supported)"
            )


def _validate_rendered_path(name: str, path: str) -> None:
    if (
        not path.strip()
        or path.startswith(("/", "-"))
        or ".." in path
        or "\\" in path
        or any(ord(character) < 32 for character in path)
    ):
        raise DestinationError(
            f"destination {name!r} has an invalid 'path_template' value "
            "(must stay below the destination root, with no leading '-', '..', "
            "backslashes, or control characters)"
        )


def _required_string(name: str, entry: dict[str, object], field: str) -> str:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        raise DestinationError(
            f"destination {name!r} is missing required field {field!r}"
        )
    return value


def _scrub(text: str, secrets: list[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


def target_identity(config: DestinationConfig) -> str:
    return json.dumps(destination_coordinates(config), sort_keys=True)


def require_recorded_target(config: DestinationConfig, recorded: str | None) -> None:
    if recorded != target_identity(config):
        raise DestinationError(
            "The document destination has changed. Use a new destination name to deliver to a different repository or branch."
        )


def bind_legacy_deliveries(conn: sqlite3.Connection) -> None:
    """Pin older delivery records once; unresolved targets remain disabled."""
    rows = conn.execute(
        "SELECT id, delivery_destination FROM generated_documents WHERE delivery_destination IS NOT NULL AND delivery_target IS NULL"
    ).fetchall()
    if not rows:
        return
    try:
        configured = load_destinations()
    except (ValueError, RuntimeError):
        configured = {}
    from .. import docs_store

    with conn:
        for row in rows:
            destination = configured.get(row["delivery_destination"])
            conn.execute(
                "UPDATE generated_documents SET delivery_target = ? WHERE id = ?",
                (target_identity(destination) if destination else "{}", row["id"]),
            )
        docs_store.backfill_delivery_receipts(conn)


_publication_locks: dict[str, threading.Lock] = {}
_publication_locks_guard = threading.Lock()


def publication_lock(document_id: str) -> threading.Lock:
    with _publication_locks_guard:
        if document_id not in _publication_locks:
            _publication_locks[document_id] = threading.Lock()
        return _publication_locks[document_id]


def publishing_destination(
    row: sqlite3.Row, name: str
) -> tuple[DestinationConfig, str]:
    """Resolve a new target or reuse its recorded coordinates and approved binding."""
    from pydantic import BaseModel, ConfigDict, ValidationError

    from .. import github_credentials, product_settings

    class Coordinates(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        host: str
        owner: str
        repo: str
        base_branch: str

    recorded_name = row["delivery_destination"]
    if recorded_name is not None and recorded_name != name:
        raise DestinationError(
            "This document already has a publishing destination. Use its recorded destination."
        )
    binding_name = row["delivery_binding"]
    if binding_name is not None and recorded_name is not None:
        try:
            coordinates = Coordinates.model_validate_json(
                row["delivery_target"] or "{}"
            )
            binding = github_credentials.documentation_settings(
                str(binding_name), coordinates.owner, coordinates.repo
            )
            if binding["host"] != coordinates.host:
                raise DestinationError(
                    "The recorded publishing credential is no longer authorized for this host."
                )
            config = DestinationConfig(
                name=str(recorded_name),
                type="github",
                path_template=str(row["delivery_path"]),
                settings={**coordinates.model_dump(), **binding},
            )
            _validate_github(config)
            return config, str(binding_name)
        except (ValidationError, ValueError):
            raise DestinationError(
                "The recorded publishing target or credential binding is unavailable."
            ) from None
    settings = product_settings.get(product_settings.DocumentationSettings)
    selected = next((item for item in settings.destinations if item.name == name), None)
    if selected is None:
        raise DestinationError("The publishing destination is unavailable.")
    configured = selected.destination()
    if recorded_name is not None:
        require_recorded_target(configured, row["delivery_target"])
    return configured, selected.binding
