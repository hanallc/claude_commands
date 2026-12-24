"""Share the reads of the item details, the linked Review status and the counts of the Studio.

On a busy machine one read can last longer than a request of the browser. The read continues on the server, and the
browser asks for the same read again.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field

from scripts.production import record_store
from scripts.review_links import full_cleanup, studio_cache


@dataclass(frozen=True)
class LinkedReviewAnswer:
    body: bytes
    status: int = 200


@dataclass(frozen=True)
class FinishedRead[Answer]:
    started: float
    view: record_store.ListView
    answer: Answer


# The oldest answer goes away when a new query needs its place.
KEPT_ANSWERS = 32


@dataclass
class LinkedReviewReads[Answer = LinkedReviewAnswer]:
    """Run one read at a time for each query and give it to every request that it covers."""
    build: Callable[[str], Answer]
    # The time of the last save in the browser. A read that began before it can miss that save.
    saved_at: Callable[[], float] = field(default=lambda: -math.inf, kw_only=True)
    _clock: studio_cache.ReadClock = field(default_factory=studio_cache.ReadClock, init=False)
    _running: dict[str, Future[FinishedRead[Answer]]] = field(default_factory=dict, init=False)
    _finished: dict[str, FinishedRead[Answer]] = field(default_factory=dict, init=False)
    _closed: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def read(self, query: str, started: float, deadline: float = math.inf, continuation: str = ""
             ) -> Answer | studio_cache.PendingRefresh:
        """Give a read that began after this request and after the last save of the user."""
        started = self._clock.first_start(continuation, started)
        while True:
            view = record_store.current_list_view()
            earliest = max(started, self.saved_at())
            with self._lock:
                finished = self._finished.get(query)
                if finished is not None and finished.started >= earliest and finished.view == view:
                    return finished.answer
                if self._closed:
                    raise studio_cache.StudioClosed("Linked Review reads are closed")
                running = self._running.get(query)
                if running is None:
                    running = self._start(query)
            remaining = None if math.isinf(deadline) else max(0, deadline - time.monotonic())
            if not wait((running,), timeout=remaining).done:
                return self._clock.pending(started)
            # An unexpected error goes to each request that waited for this read.
            _ = running.result()

    def kept(self, query: str) -> FinishedRead[Answer] | None:
        """Give the last answer at once, also when its sources changed. The caller decides if it can use the answer."""
        view = record_store.current_list_view()
        with self._lock:
            finished = self._finished.get(query)
        return finished if finished is not None and finished.view == view else None

    def close(self, timeout: float) -> None:
        """Start no more reads and wait for the ones in progress."""
        with self._lock:
            self._closed = True
            running = tuple(self._running.values())
        _ = wait(running, timeout=timeout)

    def _start(self, query: str) -> Future[FinishedRead[Answer]]:
        """Start a read while the caller holds the lock."""
        running: Future[FinishedRead[Answer]] = Future()
        threading.Thread(target=self._run, args=(query, running), name="linked-reviews", daemon=True).start()
        self._running[query] = running
        return running

    @full_cleanup.PAGE_SERVER.work()
    def _run(self, query: str, running: Future[FinishedRead[Answer]]) -> None:
        # The start time comes before the first source read.
        started = time.monotonic()
        try:
            view, answer = record_store.stable_list_read(lambda: (record_store.list_view(), self.build(query)))
        except BaseException as error:
            with self._lock:
                del self._running[query]
            running.set_exception(error)
            return
        finished = FinishedRead(started, view, answer)
        with self._lock:
            del self._running[query]
            _ = self._finished.pop(query, None)
            self._finished[query] = finished
            if len(self._finished) > KEPT_ANSWERS:
                del self._finished[next(iter(self._finished))]
        running.set_result(finished)
