"""Background threads: periodic workers and one-off runs.

A `Worker` owns the daemon thread of a periodic, wakeable job, its lifecycle
and error reporting; the feature module keeps what a pass does, its
eligibility, claims and retry policy. A worker's `session` opens what its
passes share (a connection of its own, opened on the worker thread) and closes
it when the worker stops.

`Runs` tracks one-off runs, one daemon thread each; the feature module keeps
admission and what a run does.
"""

from __future__ import annotations

import contextvars
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Generic, TypeVar

from . import store, timestamps

logger = logging.getLogger(__name__)

S = TypeVar("S")


@dataclass(frozen=True)
class WorkerStatus:
    name: str
    last_success: str | None = None
    failure: str | None = None
    stopped: bool = False


_status: dict[str, WorkerStatus] = {}


def statuses() -> list[WorkerStatus]:
    """The latest pass in this process, without provider errors or job inputs."""
    return sorted(_status.copy().values(), key=lambda item: item.name)


@contextmanager
def no_session() -> Iterator[None]:
    yield


@contextmanager
def substrate_connection(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """A substrate connection of the worker's own, so its blocking SQLite
    calls never share a request thread's connection."""
    with closing(
        store.connect(
            data_dir / "mycelium.db", history_path=data_dir / "mycelium-history.db"
        )
    ) as conn:
        yield conn


class Worker(Generic[S]):
    """Runs `run_pass` every `interval` seconds and whenever woken.

    With `delay_first`, the first pass waits one interval after start. A pass
    that raises is logged and the next one runs on schedule.
    """

    def __init__(
        self,
        name: str,
        run_pass: Callable[[S], object],
        *,
        interval: float,
        session: Callable[[], AbstractContextManager[S]],
        delay_first: bool = False,
    ) -> None:
        self.name = name
        self.interval = interval
        self._run_pass = run_pass
        self._session = session
        self._delay_first = delay_first
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()

    def start(self) -> None:
        """Start the thread unless one is still running."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
        self._thread.start()

    def wake(self) -> None:
        """Run a pass now. A no-op until the worker is started."""
        self._wake.set()

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the thread to finish and wait for it.

        Keeps the reference when the wait times out, so `start` refuses a
        second thread on the same work while the first is still finishing.
        """
        self._stop.set()
        self._wake.set()
        if self._thread is None:
            return
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("%s did not stop within %.1fs", self.name, timeout)
            return
        self._thread = None
        _status.pop(self.name, None)

    def _loop(self) -> None:
        _status[self.name] = WorkerStatus(self.name)
        try:
            with self._session() as state:
                if self._delay_first:
                    self._pause()
                while not self._stop.is_set():
                    try:
                        self._run_pass(state)
                    except Exception as exc:
                        _status[self.name] = replace(
                            _status[self.name], failure=type(exc).__name__
                        )
                        logger.exception("%s pass failed", self.name)
                    else:
                        _status[self.name] = WorkerStatus(
                            self.name, last_success=timestamps.now()
                        )
                    self._pause()
        except Exception as exc:
            _status[self.name] = replace(_status[self.name], failure=type(exc).__name__)
            logger.exception("%s stopped", self.name)
        finally:
            if self._stop.is_set():
                _status.pop(self.name, None)
            else:
                _status[self.name] = replace(_status[self.name], stopped=True)

    def _pause(self) -> None:
        self._wake.wait(self.interval)
        self._wake.clear()


class Runs:
    """One daemon thread per run, each in a copy of the context that spawned
    it. A run is tracked under its key until it returns or raises."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._threads: dict[str, threading.Thread] = {}

    def spawn(self, key: str, run: Callable[[], object]) -> None:
        context = contextvars.copy_context()

        def tracked() -> None:
            try:
                context.run(run)
            finally:
                self._threads.pop(key, None)

        thread = threading.Thread(
            target=tracked, daemon=True, name=f"{self._name}-{key}"
        )
        self._threads[key] = thread
        try:
            thread.start()
        except Exception:
            del self._threads[key]
            raise

    def __contains__(self, key: str) -> bool:
        return key in self._threads

    def wait_all(self, timeout: float = 10.0) -> None:
        """Wait for every run, including runs spawned meanwhile, giving up
        when one outlasts `timeout`."""
        while self._threads:
            for thread in list(self._threads.values()):
                thread.join(timeout)
                if thread.is_alive():
                    return
