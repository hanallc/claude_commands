"""Let the item reads of the user run before the start jobs of the server.

A start job and an item read share one Python process, so a read beside a job is slow. After a code restart the server
has the Studio page of the server before it, and nothing waits for the jobs. They then run one at a time.
Without this page, a page load waits for the first Studio render, so this render starts at once. The other jobs run after
it, because a Review build beside it doubles its time (List 6415).
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum

# The jobs wait until this long passed with no item read.
QUIET_SECONDS = 2.0
# This long after the start, each job runs, also when item reads continue.
HARD_END_SECONDS = 15.0


class StartJob(IntEnum):
    """The start jobs in their order. The end of the Review build starts a Studio render, so Review goes first.
    No page waits for the snapshot sweep or the reply proof check, so they go last."""
    REVIEW = 0
    STUDIO = 1
    INDEX = 2
    SWEEP = 3
    REPLY_PROOFS = 4


@dataclass
class StartOrder:
    """Without a call of hold, no job waits."""
    _end: float = field(default=-math.inf, init=False)
    _quiet_since: float = field(default=-math.inf, init=False)
    _reads: int = field(default=0, init=False)
    # A job that ended, or that a page or a save needs now.
    _finished: set[StartJob] = field(default_factory=set, init=False)
    _needed: set[StartJob] = field(default_factory=set, init=False)
    _stopped: bool = field(default=False, init=False)
    _condition: threading.Condition = field(default_factory=threading.Condition, init=False)

    def hold(self) -> None:
        """Make the jobs wait. Call it before they start."""
        with self._condition:
            self._quiet_since = time.monotonic()
            self._end = self._quiet_since + HARD_END_SECONDS

    @contextmanager
    def item_read(self) -> Generator[None]:
        with self._condition:
            self._reads += 1
        try:
            yield
        finally:
            with self._condition:
                self._reads -= 1
                self._quiet_since = time.monotonic()
                self._condition.notify_all()

    def need(self, *jobs: StartJob) -> None:
        """Start these jobs at once, because the user waits for their result."""
        with self._condition:
            if not self._needed.issuperset(jobs):
                self._needed.update(jobs)
                self._condition.notify_all()

    def finish(self, job: StartJob) -> None:
        with self._condition:
            if job not in self._finished:
                self._finished.add(job)
                self._condition.notify_all()

    def stop(self) -> None:
        """End each wait. The jobs that wait do not run."""
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def wait_for_needed_jobs(self) -> bool:
        """Wait only for jobs that a reader needs. Return False when the server stops."""
        with self._condition:
            while not self._stopped and self._needed - self._finished:
                remaining = self._end - time.monotonic()
                if remaining <= 0:
                    break
                _ = self._condition.wait(remaining)
            return not self._stopped

    def wait_turn(self, job: StartJob) -> bool:
        """Wait until this job can run. Return False when the server stops."""
        with self._condition:
            while not self._stopped:
                now = time.monotonic()
                start = self._start(job)
                if now >= start:
                    return True
                _ = self._condition.wait(start - now)
            return False

    def _start(self, job: StartJob) -> float:
        """Return the start time of this job if nothing changes before it."""
        if job in self._needed:
            return -math.inf
        # The user waits for a needed job, and a job beside it makes that wait longer.
        if (self._reads or self._needed - self._finished
                or any(earlier not in self._finished for earlier in StartJob if earlier < job)):
            return self._end
        return min(self._end, self._quiet_since + QUIET_SECONDS)
