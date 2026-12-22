"""Plan and explicitly upload one complete site from the administrative UI."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from pydantic import Field, computed_field

from .. import (
    documentation_profiles,
    errors,
    prompt_store,
    quarantine,
    runtime,
    site_settings,
    timestamps,
    website_pages,
)
from ..audiences import Audience
from ..site_settings import Destination, Model, Settings
from . import site, site_astro, site_guides, site_package
from . import site_publishers as publishers

# A single process owns an instance. Never hold a SQLite transaction across
# object storage I/O. Serialize reconfiguration with uploads to avoid a stale
# delete racing another publisher, even across a destination rename.
_busy = threading.Lock()


@contextmanager
def _exclusive() -> Iterator[None]:
    if not _busy.acquire(blocking=False):
        raise errors.Conflict("A website operation is in progress. Try again shortly.")
    try:
        yield
    finally:
        _busy.release()


class Progress(Model):
    """A snapshot of the server's view of a build or upload."""

    id: str
    stage: str
    started_at: str
    stage_started_at: str
    timeout_seconds: int = 0
    error: str = ""

    @computed_field
    def reported_at(self) -> str:
        # Sample on each response, including polls in a long-running stage.
        # A browser with a different wall clock can still show elapsed time.
        return timestamps.now()


class Release(Model):
    digest: str
    files: int
    bytes: int
    commit: str = ""


class Plan(Release):
    added: int
    changed: int
    removed: int
    additions: list[str]
    updates: list[str]
    removals: list[str]
    pages: list[str]
    upload_bytes: int
    full: bool
    cache_paths: list[str]
    incomplete: bool
    retained: dict[str, str]
    needs_publish: bool
    # Documents of the profile this build leaves out: they have no website page.
    unplaced: list[str] = Field(default_factory=list)
    # What changes for readers. Set when publishing also saves live addresses.
    guides: site_guides.GuideChanges | None = None


class Receipt(Release):
    published_at: str
    published_by: str
    public_url: str
    uploaded: int | None = None
    upload_bytes: int | None = None


class _Inventory(Model):
    # Only active, acknowledged writes can be reused or deleted. Superseded
    # assets stay discoverable by path and retirement date for manual cleanup.
    active: dict[str, str] = Field(default_factory=dict)
    retired: dict[str, str] = Field(default_factory=dict)
    distribution_id: str = ""
    incomplete: bool = False


class View(Settings):
    connections: list[site_settings.Connection]
    profiles: list[str]
    receipts: dict[str, Receipt]
    incomplete: list[str]
    astro_enabled: bool


def _profiles() -> dict[str, Audience]:
    catalogue = documentation_profiles.capture()
    # Existing "publish only to" rules name repositories. Never treat a site
    # with a matching display name as one of those approved repositories.
    return {
        item.name: audience
        for item in catalogue.profiles
        if not item.destinations
        and (audience := catalogue.audience(item.name)) is not None
        and audience.scope == "external"
    }


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _identity(target: publishers.S3Target) -> str:
    # Editing a display name or title does not change the managed location.
    return _hash([target.endpoint.rstrip("/").lower(), target.bucket, target.prefix])


def _previous(key: str) -> tuple[Receipt | None, _Inventory]:
    row = (
        prompt_store.connection()
        .execute("SELECT receipt, files FROM site_uploads WHERE target=?", (key,))
        .fetchone()
    )
    if not row:
        return None, _Inventory()
    receipt = Receipt.model_validate_json(row["receipt"]) if row["receipt"] else None
    data = json.loads(row["files"])
    if not isinstance(data.get("active"), dict):
        # Older instances stored only a flat path-to-hash map.
        return receipt, _Inventory(active=data, incomplete=receipt is None)
    return receipt, _Inventory.model_validate(data)


def _record(key: str, receipt: Receipt | None, inventory: _Inventory) -> None:
    prompt_store.connection().execute(
        "INSERT OR REPLACE INTO site_uploads(target, receipt, files) VALUES (?,?,?)",
        (
            key,
            receipt.model_dump_json() if receipt else "",
            inventory.model_dump_json(),
        ),
    )


def view() -> View:
    settings = site_settings.read(prompt_store.connection())
    receipts = {}
    incomplete = []
    for d in settings.destinations:
        try:
            target = d.target()
        except ValueError:
            # An operator can remove a connection between visits. Keep the
            # destination editable, but do not assume the old address.
            continue
        receipt, inventory = _previous(_identity(target))
        if inventory.incomplete:
            incomplete.append(d.name)
        if receipt is not None:
            receipts[d.name] = receipt
    return View(
        **settings.model_dump(),
        profiles=list(_profiles()),
        connections=site_settings.choices(),
        receipts=receipts,
        incomplete=incomplete,
        astro_enabled=site_astro.enabled(),
    )


def _settings(revision: int) -> Settings:
    settings = site_settings.read(prompt_store.connection())
    if settings.revision != revision:
        raise errors.Conflict("Website settings changed. Refresh destinations.")
    return settings


def _validate(settings: Settings, previous: Settings) -> None:
    profiles = _profiles()
    used: list[tuple[str, str, str]] = []
    for d in settings.destinations:
        if d.profile not in profiles and d not in previous.destinations:
            raise ValueError(
                "Choose an external profile without repository restrictions."
            )
        try:
            target = d.target()
        except ValueError:
            if d in previous.destinations:
                continue
            raise
        prefix = d.prefix + "/" if d.prefix else ""
        endpoint = target.endpoint.rstrip("/").lower()
        for host, bucket, path in used:
            if (
                host == endpoint
                and bucket == d.bucket
                and (prefix.startswith(path) or path.startswith(prefix))
            ):
                raise ValueError("Use separate, non-overlapping site prefixes.")
        used.append((endpoint, d.bucket, prefix))


def save(settings: Settings) -> View:
    with _exclusive():
        conn = prompt_store.connection()
        with prompt_store._writing(conn):
            previous = _settings(settings.revision)
            _validate(settings, previous)
            if settings != previous:
                site_settings.write(
                    conn,
                    settings.model_copy(update={"revision": previous.revision + 1}),
                )
        return view()


def _destination(name: str, revision: int) -> Destination:
    if quarantine.active():
        raise ValueError("Website publishing is disabled in quarantine.")
    settings = _settings(revision)
    _validate(settings, settings)
    for d in settings.destinations:
        if d.name == name:
            return d
    raise ValueError("Select a saved website destination.")


def check(name: str, revision: int) -> str:
    return publishers.check(_destination(name, revision).target())


@dataclass(frozen=True)
class _Prepared:
    destination: Destination
    target: publishers.S3Target
    key: str
    content: dict[str, bytes]
    hashes: dict[str, str]
    last: Receipt | None
    inventory: _Inventory
    plan: Plan
    guides: tuple[site_guides.Placed, ...] = ()


def source(name: str, revision: int) -> tuple[Destination, Audience]:
    d = _destination(name, revision)
    audience = _profiles().get(d.profile)
    if audience is None:
        raise ValueError("The writing profile no longer allows public site deployment.")
    return d, audience


def _prepare(
    name: str,
    revision: int,
    package: bytes | None,
    artifact: site_astro.Artifact | None = None,
    full: bool = False,
) -> _Prepared:
    d, audience = source(name, revision)
    target = d.target()
    if (package is not None) != (d.renderer == "bundle") or (artifact is not None) != (
        d.renderer == "astro"
    ):
        raise ValueError("Use the configured website source for this destination.")
    if artifact:
        site_astro.check_pages(artifact, d)
        package = artifact.package
    commit = artifact.commit if artifact else ""
    try:
        files = (
            site.render_public(d.profile, title=d.title)
            if package is None
            else site_package.render(package, d.profile, audience)
        )
    except site.SiteRefused as exc:
        raise ValueError(str(exc)) from exc
    size = sum(map(len, files.values()))
    if (
        not files.get("index.html")
        or len(files) > site_package.MAX_FILES
        or size > site_package.MAX_RELEASE
    ):
        raise ValueError(
            "A website needs an index and may contain at most 10,000 files and 256 MiB."
        )
    key = _identity(target)
    last, inventory = _previous(key)
    previous = inventory.active
    publishers.validate_paths(target, files.keys() | previous.keys())
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
    # Bind confirmation to both sides of the comparison. Never trust a client
    # to supply previous paths, an arbitrary bucket or edited files at upload.
    digest = _hash(
        [
            key,
            asdict(target),
            inventory.model_dump(),
            full,
            d.model_dump(),
            revision,
            audience.id,
            last.digest if last else None,
            commit,
            hashlib.sha256(package).hexdigest() if package else None,
            hashes,
        ]
    )
    release = Release(digest=digest, files=len(files), bytes=size, commit=commit)
    plan = _changes(
        target,
        inventory,
        files,
        hashes,
        release,
        full=full,
        selective=d.selective_invalidation,
    )
    return _Prepared(
        d,
        target,
        key,
        files,
        hashes,
        last,
        inventory,
        plan,
        artifact.guides if artifact and _only_destination(d) else (),
    )


def _only_destination(d: Destination) -> bool:
    """A profile on several sites has no single live address per document."""
    settings = site_settings.read(prompt_store.connection())
    return sum(other.profile == d.profile for other in settings.destinations) == 1


@dataclass(frozen=True)
class _Guides:
    rows: list[sqlite3.Row]
    located: list[site_guides.Located]
    removed: list[sqlite3.Row]


def _guides(prepared: _Prepared) -> _Guides:
    url = prepared.destination.public_url
    placed, others = website_pages.of_profile(
        runtime.drafts_db(), prepared.destination.profile
    )
    rows = placed + others
    located = site_guides.locate(prepared.guides, prepared.content, url)
    removed = site_guides.withdrawn(
        rows, located, prepared.content, prepared.inventory.active, url
    )
    return _Guides(rows, located, removed)


def _guide_changes(prepared: _Prepared) -> site_guides.GuideChanges | None:
    if not prepared.guides:
        return None
    guides, plan = _guides(prepared), prepared.plan
    return site_guides.compare(
        guides.rows,
        prepared.guides,
        guides.located,
        guides.removed,
        {*plan.additions, *plan.updates, *plan.removals},
        prepared.destination.public_url,
    )


def _addresses_unsaved(prepared: _Prepared) -> bool:
    if not prepared.guides:
        return False
    guides = _guides(prepared)
    return site_guides.unsaved(guides.rows, guides.located, guides.removed)


def _save_addresses(prepared: _Prepared) -> None:
    if prepared.guides:
        guides = _guides(prepared)
        site_guides.save_addresses(runtime.drafts_db(), guides.located, guides.removed)


def _clear_addresses(prepared: _Prepared, deleted: Collection[str]) -> None:
    if prepared.guides and deleted:
        gone = site_guides.at_files(
            _guides(prepared).rows, deleted, prepared.destination.public_url
        )
        site_guides.save_addresses(runtime.drafts_db(), [], gone)


def _changes(
    target: publishers.S3Target,
    inventory: _Inventory,
    files: dict[str, bytes],
    hashes: dict[str, str],
    release: Release,
    *,
    full: bool,
    selective: bool,
) -> Plan:
    previous = inventory.active
    added = sorted(files.keys() - previous.keys())
    changed = sorted(
        p for p in files.keys() & previous.keys() if full or hashes[p] != previous[p]
    )
    obsolete = previous.keys() - files.keys()
    removed = sorted(p for p in obsolete if not publishers.retained(p))
    # A previously retired file may have been manually withdrawn. If it
    # returns, upload it again instead of assuming it is still public.
    retained = {p: date for p, date in inventory.retired.items() if p not in files}
    retained.update({p: "" for p in sorted(obsolete) if publishers.retained(p)})
    paths = publishers.cache_paths(
        target,
        reset=full or target.distribution_id != inventory.distribution_id,
        selective=selective,
        added=added,
        changed=changed,
        removed=removed,
    )
    return Plan(
        **release.model_dump(),
        upload_bytes=sum(len(files[p]) for p in added + changed),
        full=full,
        cache_paths=paths,
        incomplete=inventory.incomplete,
        retained=retained,
        needs_publish=bool(
            added or changed or obsolete or paths or inventory.incomplete
        ),
        added=len(added),
        changed=len(changed),
        additions=added,
        updates=changed,
        removed=len(removed),
        removals=removed,
        pages=sorted(path for path in files if path.endswith(".html"))
        if release.commit
        else [],
    )


def plan(name: str, revision: int, package: bytes | None, full: bool = False) -> Plan:
    with _exclusive():
        return _prepare(name, revision, package, full=full).plan


def review_build(
    name: str, revision: int, artifact: site_astro.Artifact, full: bool = False
) -> tuple[Plan, dict[str, bytes]]:
    with _exclusive():
        prepared = _prepare(name, revision, None, artifact, full)
        plan = prepared.plan.model_copy(
            update={
                "unplaced": list(artifact.unplaced),
                "guides": _guide_changes(prepared),
                "needs_publish": prepared.plan.needs_publish
                or _addresses_unsaved(prepared),
            }
        )
        return plan, prepared.content


def publish(
    name: str,
    revision: int,
    package: bytes | None,
    digest: str,
    actor: str,
    artifact: site_astro.Artifact | None = None,
    full: bool = False,
    *,
    progress: publishers.PublishProgress | None = None,
) -> Receipt:
    with _exclusive():
        prepared = _prepare(name, revision, package, artifact, full)
        release = prepared.plan
        if release.digest != digest:
            raise errors.Conflict(
                "Website changes no longer match. Review changes again."
            )
        if not release.needs_publish:
            assert prepared.last is not None
            _save_addresses(prepared)
            if progress is not None:
                progress("No website changes to publish", 0, 0, 0, 0)
            return prepared.last

        upload_files = release.added + release.changed
        if progress is not None:
            progress("Preparing to publish", 0, upload_files, 0, release.upload_bytes)
        # Before network I/O mark affected existing keys as uncertain. A
        # timeout or server crash can happen after S3 accepts a write. Never
        # reuse an uncertain hash, or claim ownership of an unconfirmed new key.
        previous = prepared.inventory.active
        affected = set(release.updates + release.removals)
        unchanged = (previous.keys() & prepared.hashes.keys()) - affected
        pending = _Inventory(
            active={p: "" if p in affected else h for p, h in previous.items()},
            retired=prepared.inventory.retired,
            incomplete=True,
        )
        _record(prepared.key, prepared.last, pending)
        try:
            publishers.publish(
                prepared.target,
                prepared.content,
                previous=previous.keys(),
                unchanged=unchanged,
                invalidations=release.cache_paths,
                **({"progress": progress} if progress is not None else {}),
            )
        except publishers.PublisherError as exc:
            # A retry no longer knows these pages were part of this website.
            _clear_addresses(prepared, exc.deleted)
            for path in exc.uploaded:
                pending.active[path] = prepared.hashes[path]
                pending.retired.pop(path, None)
            for path in exc.deleted:
                pending.active.pop(path, None)
            _record(prepared.key, prepared.last, pending)
            raise
        # Before the receipt: if this fails, the release stays unfinished and
        # publishing again saves the addresses.
        _save_addresses(prepared)
        receipt = Receipt(
            digest=digest,
            files=release.files,
            bytes=release.bytes,
            uploaded=upload_files,
            upload_bytes=release.upload_bytes,
            commit=release.commit,
            published_at=timestamps.now(),
            published_by=actor,
            public_url=prepared.destination.public_url,
        )
        if progress is not None:
            progress(
                "Saving the deployment receipt",
                upload_files,
                upload_files,
                release.upload_bytes,
                release.upload_bytes,
            )
        _record(
            prepared.key,
            receipt,
            _Inventory(
                active=prepared.hashes,
                retired={
                    p: date or receipt.published_at
                    for p, date in release.retained.items()
                },
                distribution_id=prepared.target.distribution_id,
            ),
        )
        return receipt
