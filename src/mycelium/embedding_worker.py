"""Background retry worker for statements and names pending embeddings.

A failing batch is halved on each later pass until the row that fails it
is alone. A row failing alone is set aside so the rest embed past it, and
once others embed it is tried alone again: only a failure then, while the
provider works, counts in `automation_stops`. Past `embedding_retries` the
row is passed over until its text changes or an admin retries it. A
provider outage fails every row alike and so counts against none.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import automation_stops, embed, store, workers
from .server import indexes

BATCH = 256


@dataclass
class Isolation:
    """What one worker learned of failing rows since it started."""

    batch: int = BATCH
    #: Rows that failed alone, by key.
    suspects: dict[str, indexes.Pending] = field(default_factory=dict)


def run_pass(state: Isolation, stop: threading.Event | None = None) -> int:
    """Embed what is pending, isolating rows that fail. Returns how many
    rows were embedded."""
    total = 0
    while stop is None or not stop.is_set():
        requested = state.batch
        rows = indexes.pending(requested, state.suspects)
        if not rows:
            break
        try:
            total += indexes.embed_pending(rows)
        except embed.EmbeddingError:
            if len(rows) == 1:
                state.suspects[rows[0].key] = rows[0]
            else:
                state.batch = max(1, len(rows) // 2)
            # The provider refuses calls for a while after a failure.
            return total
        state.batch = BATCH
        if len(rows) < requested:
            break
    if total:
        _recheck(state)
    return total


def _recheck(state: Isolation) -> None:
    """Try each set-aside row alone while the provider works, counting a
    failure, and stop at the first: the provider then refuses for a while."""
    for key, row in list(state.suspects.items()):
        try:
            indexes.embed_pending([row])
        except embed.EmbeddingError as exc:
            reason = f"Embedding the {row.kind} failed while others embedded: {exc}"
            conn = store.substrate_connection()
            with store.transaction(conn):
                stopped = automation_stops.fail(
                    conn,
                    "embedding",
                    key,
                    row.text,
                    reason[:500],
                    retries=automation_stops.limits().embedding_retries,
                    now=datetime.now(UTC),
                )
            if stopped:
                del state.suspects[key]
            return
        del state.suspects[key]


@contextmanager
def _isolation() -> Iterator[Isolation]:
    yield Isolation()


_stopping = threading.Event()
_worker = workers.Worker(
    "embedding-worker",
    lambda state: run_pass(state, _stopping),
    interval=30.0,
    session=_isolation,
)


def start() -> None:
    if _worker.running():
        return
    _stopping.clear()
    _worker.start()


def stop(timeout: float = 5.0) -> None:
    """Stop the worker, ending a pass in progress after its current batch."""
    _stopping.set()
    _worker.stop(timeout)
