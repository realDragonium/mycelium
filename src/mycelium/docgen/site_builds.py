"""One bounded, administrator-owned preview in this single-process instance.

The build is separate from publishing. Nothing in this module uploads a site.
The HTTP confirmation retrieves the reviewed artifact and the publisher
independently rechecks all live inputs against the plan.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass

from .. import errors, quarantine, timestamps, workers
from . import site_astro, site_package
from . import site_deployments as sites

_TTL = 30 * 60
_runs = workers.Runs("website")
_lock = threading.Lock()
_logger = logging.getLogger(__name__)


class Status(sites.Progress):
    plan: sites.Plan | None = None

    def at(
        self,
        stage: str,
        *,
        timeout: int = 0,
        plan: sites.Plan | None = None,
        error: str = "",
    ) -> Status:
        return Status(
            id=self.id,
            started_at=self.started_at,
            stage=stage,
            stage_started_at=timestamps.now(),
            timeout_seconds=timeout,
            plan=plan,
            error=error,
        )


@dataclass
class _Job:
    actor: str
    name: str
    revision: int
    status: Status
    full: bool
    artifact: site_astro.Artifact | None = None
    files: dict[str, bytes] | None = None
    expires: float = 0


_current: _Job | None = None
_expiry: threading.Timer | None = None


def _discard(key: str) -> None:
    global _current
    with _lock:
        if _current and _current.status.id == key:
            _current = None


def _run(job: _Job) -> None:
    def progress(stage: str, timeout: int) -> None:
        with _lock:
            job.status = job.status.at(stage, timeout=timeout)

    key = job.status.id
    try:
        destination, audience = sites.source(job.name, job.revision)
        artifact = site_astro.build(destination, audience, progress)
        progress("Verifying approvals and comparing deployment files", 0)
        plan, files = sites.review_build(job.name, job.revision, artifact, job.full)
        status = job.status.at("Ready for review", plan=plan)
    except ValueError as exc:
        status = job.status.at(
            "Build failed", error=f"{job.status.stage} failed. {exc}"
        )
    except Exception as exc:
        _logger.error("Website build failed (%s)", type(exc).__name__)
        status = job.status.at(
            "Build failed",
            error=f"{job.status.stage} failed. Check the server logs and retry.",
        )
    global _expiry
    with _lock:
        if status.plan:
            job.artifact, job.files = artifact, files
        job.status = status
        job.expires = time.monotonic() + _TTL
        _expiry = threading.Timer(_TTL, _discard, args=(key,))
        _expiry.daemon = True
        _expiry.start()


def start(
    name: str,
    revision: int,
    actor: str,
    full: bool = False,
    operation_id: str | None = None,
) -> Status:
    global _current
    destination, _ = sites.source(name, revision)
    if destination.renderer != "astro":
        raise ValueError("Select an Astro website to start a build.")
    if not site_astro.enabled():
        raise ValueError(
            "Set MYCELIUM_ASTRO_IMAGE on the server to enable Astro builds."
        )
    now = timestamps.now()
    job = _Job(
        actor,
        name,
        revision,
        Status(
            id=operation_id or secrets.token_urlsafe(24),
            stage="Starting build",
            started_at=now,
            stage_started_at=now,
        ),
        full,
    )
    with _lock:
        if _current and _current.status.id == job.status.id:
            raise errors.Conflict("This build was already requested. Check its status.")
        if _current and not _current.expires and _current.status.id in _runs:
            raise errors.Conflict("A website build is in progress. Try again shortly.")
        if _expiry:
            _expiry.cancel()
        _current = job
        # Publish the job and register its thread together so status polling
        # can distinguish a crashed run from one that has not started yet.
        try:
            _runs.spawn(job.status.id, lambda: _run(job))
        except Exception:
            _current = None
            raise
    return job.status


def _get(key: str, actor: str) -> _Job:
    if quarantine.active():
        raise ValueError("Site publishing is disabled while in quarantine.")
    with _lock:
        job = _current
        if (
            not job
            or job.status.id != key
            or job.actor != actor
            or (job.expires and job.expires <= time.monotonic())
        ):
            raise errors.Conflict(
                "Build unavailable. It may have expired or the server restarted. Build again."
            )
        if not job.expires and key not in _runs:
            job.status = job.status.at(
                "Build failed",
                error=f"The build stopped unexpectedly during {job.status.stage}. No website was published. Build again.",
            )
            job.expires = time.monotonic() + _TTL
        return job


def status(key: str, actor: str) -> Status:
    return _get(key, actor).status


def preview(key: str, actor: str) -> dict[str, bytes]:
    job = _get(key, actor)
    if not job.files or not job.artifact:
        raise errors.Conflict("The site is not ready to preview.")
    destination, audience = sites.source(job.name, job.revision)
    site_package.revalidate(job.artifact.package, destination.profile, audience)
    return job.files


def confirmed(
    key: str, actor: str, name: str, revision: int, digest: str
) -> site_astro.Artifact:
    job = _get(key, actor)
    if (
        job.name != name
        or job.revision != revision
        or job.artifact is None
        or job.status.plan is None
        or job.status.plan.digest != digest
    ):
        raise errors.Conflict("Select the reviewed build for this destination.")
    return job.artifact
