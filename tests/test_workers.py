"""The background worker runner: passes, errors, wake-ups and shutdown."""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from mycelium import workers


def test_a_failing_pass_does_not_end_the_worker_and_stop_closes_its_session():
    events: list[str] = []
    passed = threading.Event()

    @contextmanager
    def session() -> Iterator[str]:
        events.append("open")
        yield "conn"
        events.append("close")

    def run_pass(conn: str) -> None:
        events.append(f"pass {conn}")
        passed.set()
        if events.count(f"pass {conn}") == 1:
            raise RuntimeError("Provider unavailable.")

    worker = workers.Worker("test-worker", run_pass, interval=60, session=session)
    worker.start()
    assert passed.wait(2)
    passed.clear()
    worker.wake()
    assert passed.wait(2)
    worker.stop()

    assert not worker.running()
    assert events == ["open", "pass conn", "pass conn", "close"]


def test_health_distinguishes_a_dead_worker_from_a_failed_pass():
    @contextmanager
    def unavailable() -> Iterator[None]:
        raise RuntimeError("private connection detail")
        yield

    worker = workers.Worker(
        "test-session", lambda _: None, interval=60, session=unavailable
    )
    worker.start()
    assert worker._thread is not None
    worker._thread.join(2)
    assert (
        workers.WorkerStatus("test-session", failure="RuntimeError", stopped=True)
        in workers.statuses()
    )
    worker.stop()


def test_a_delayed_worker_stopped_before_its_first_interval_runs_no_pass():
    passes: list[None] = []
    worker = workers.Worker(
        "test-sweep",
        passes.append,
        interval=60,
        session=workers.no_session,
        delay_first=True,
    )
    worker.start()
    worker.stop()

    assert not worker.running()
    assert passes == []


def test_a_worker_started_after_an_idle_stop_waits_out_a_failed_pass():
    pending_wakes: list[bool] = []
    paused = threading.Event()

    class RecordingWake(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            pending_wakes.append(self.is_set())
            paused.set()
            return super().wait(timeout)

    def run_pass(_: None) -> None:
        raise RuntimeError("Provider unavailable.")

    worker = workers.Worker(
        "test-worker", run_pass, interval=60, session=workers.no_session
    )
    worker._wake = RecordingWake()
    worker.stop()
    worker.start()
    assert paused.wait(2)
    worker.stop()

    assert pending_wakes == [False]


def test_a_run_sees_the_spawning_context_and_is_tracked_until_it_ends():
    actor: contextvars.ContextVar[str] = contextvars.ContextVar("actor")
    release = threading.Event()
    seen: list[str] = []

    def run() -> None:
        release.wait(2)
        seen.append(actor.get())

    runs = workers.Runs("test-run")
    actor.set("admin")
    runs.spawn("r1", run)
    actor.set("someone else")
    assert "r1" in runs
    release.set()
    runs.wait_all()

    assert seen == ["admin"]
    assert "r1" not in runs
