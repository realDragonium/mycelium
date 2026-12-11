from __future__ import annotations

import threading
from collections.abc import Callable


class Worker(threading.Thread):
    """A test thread whose failure, or failure to end, fails the test.

    A daemon, so one left blocked on a broken lock cannot hold the suite open."""

    def __init__(self, work: Callable[[], None]) -> None:
        super().__init__(daemon=True)
        self._work = work
        self._failure: BaseException | None = None

    def run(self) -> None:
        try:
            self._work()
        except BaseException as exc:
            self._failure = exc

    def finish(self, timeout: float) -> None:
        self.join(timeout)
        if self._failure is not None:
            raise self._failure
        assert not self.is_alive(), "worker did not finish"
