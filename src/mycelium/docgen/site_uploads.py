"""Monitor a confirmed publish without keeping a browser request open.

The existing publisher owns the write lock, validation, journal and receipt.
Only small, recent status records are kept in memory. A status check never
starts or retries a write, even if the original response was lost.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass

from .. import errors, quarantine, timestamps, workers
from . import site_astro
from . import site_deployments as sites

_runs = workers.Runs("website-upload")
_lock = threading.Lock()
_logger = logging.getLogger(__name__)


class Status(sites.Progress):
    last_progress_at: str
    uploaded: int = 0
    upload_files: int = 0
    transferred_bytes: int = 0
    upload_bytes: int = 0
    receipt: sites.Receipt | None = None


@dataclass
class _Upload:
    actor: str
    status: Status
    expires: float = 0

    def progress(
        self, stage: str, uploaded: int, files: int, transferred: int, size: int
    ) -> None:
        # The publisher can call this on multiple storage threads.
        with _lock:
            previous = self.status
            now = timestamps.now()
            self.status = Status(
                id=previous.id,
                started_at=previous.started_at,
                last_progress_at=now,
                stage=stage,
                stage_started_at=previous.stage_started_at
                if previous.stage == stage
                else now,
                uploaded=uploaded,
                upload_files=files,
                transferred_bytes=transferred,
                upload_bytes=size,
            )

    def finish(self, *, receipt: sites.Receipt | None = None, error: str = "") -> None:
        # Called with the lock held. Keep counts available after partial failure.
        now = timestamps.now()
        self.status = self.status.model_copy(
            update={
                "stage": "Publish failed" if error else "Publishing complete",
                "stage_started_at": now,
                "last_progress_at": now,
                "error": error,
                "receipt": receipt,
            }
        )
        self.expires = time.monotonic() + 30 * 60

    def check_run(self) -> None:
        if not self.expires and self.status.id not in _runs:
            self.finish(
                error=f"Publishing stopped unexpectedly during {self.status.stage}. "
                "Some files may have changed. Check the last upload and review changes again."
            )


# A subsequent publish must not hide an earlier outcome from a paused tab.
# No project archives, file data or request objects belong in these records.
_uploads: dict[str, _Upload] = {}
_LIMIT = 32


def drain() -> None:
    """Give an in-flight publish time to finish during graceful shutdown."""
    _runs.wait_all(timeout=10)


def start(
    name: str,
    revision: int,
    package: bytes | None,
    digest: str,
    actor: str,
    artifact: site_astro.Artifact | None,
    full: bool,
    operation_id: str | None = None,
) -> Status:
    if quarantine.active():
        raise ValueError("Website publishing is disabled in quarantine.")
    now = timestamps.now()
    initial = Status(
        id=operation_id or secrets.token_urlsafe(24),
        stage="Rechecking the reviewed website",
        started_at=now,
        stage_started_at=now,
        last_progress_at=now,
    )
    upload = _Upload(actor, initial)

    def run() -> None:
        try:
            receipt = sites.publish(
                name,
                revision,
                package,
                digest,
                actor,
                artifact,
                full,
                progress=upload.progress,
            )
        except ValueError as exc:
            with _lock:
                upload.finish(error=f"{upload.status.stage} failed. {exc}")
        except Exception as exc:
            _logger.error("Website publish failed (%s)", type(exc).__name__)
            with _lock:
                upload.finish(
                    error=f"{upload.status.stage} failed. Check the server logs and review changes again."
                )
        else:
            with _lock:
                upload.finish(receipt=receipt)

    with _lock:
        for key, prior in list(_uploads.items()):
            prior.check_run()
            if prior.expires and prior.expires <= time.monotonic():
                del _uploads[key]
        if initial.id in _uploads:
            raise errors.Conflict(
                "This publish was already requested. Check its status."
            )
        if any(key in _runs for key in _uploads):
            raise errors.Conflict(
                "A website publish is in progress. Try again shortly."
            )
        _runs.spawn(initial.id, run)
        if len(_uploads) >= _LIMIT:
            del _uploads[next(iter(_uploads))]
        _uploads[initial.id] = upload
    return initial


def status(key: str, actor: str) -> Status:
    if quarantine.active():
        raise ValueError("Website publishing is disabled in quarantine.")
    with _lock:
        upload = _uploads.get(key)
        if (
            not upload
            or upload.actor != actor
            or (upload.expires and upload.expires <= time.monotonic())
        ):
            raise errors.Conflict(
                "Publish status unavailable. Check the last upload and review changes again."
            )
        upload.check_run()
        return upload.status
