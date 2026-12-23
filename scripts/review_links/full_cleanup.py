"""Run the full memory cleanup of the page server at a quiet moment.

A full cleanup of Python reads each object of the process and stops each thread. In the page server that takes
about half a second. Python starts one after enough new objects are alive, also when no object is garbage, so each
page build could start one. The smaller cleanups read only new objects and stay automatic.
"""
from __future__ import annotations

import gc
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto

# Python starts a full cleanup when the count of smaller cleanups passes this limit. The largest C int means never.
NO_AUTOMATIC_FULL_CLEANUP = 2**31 - 1
# A page polls every 15 seconds, so this wait finds several quiet moments each minute.
QUIET_SECONDS = 2.0
# At a quiet moment, clean only after this growth: a server that leaves no loops has nothing to remove.
QUIET_GROWTH = 1.1
# With no quiet moment, clean at this growth, so the memory has a limit.
BUSY_GROWTH = 2.0


class CleanupMoment(Enum):
    QUIET = "at a quiet moment"
    BUSY = "with no quiet moment"


class UnknownSize(Enum):
    """There is no size to compare with yet."""
    NOT_STARTED = auto()
    NEXT_CHECK = auto()


@dataclass(frozen=True)
class CleanupResult:
    moment: CleanupMoment
    seconds: float
    removed: int
    objects: int

    def text(self) -> str:
        return (f"full cleanup {self.moment.value}: {self.seconds:.2f} s, "
                f"{self.removed} objects removed, {self.objects} memory blocks stay")


@dataclass
class FullCleanup:
    """Count the requests and page builds in progress, and clean when there are none."""
    clock: Callable[[], float] = time.monotonic
    memory_blocks: Callable[[], int] = sys.getallocatedblocks
    _size: int | UnknownSize = field(default=UnknownSize.NOT_STARTED, init=False)
    _working: int = field(default=0, init=False)
    _quiet_since: float = field(default=0.0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def start(self) -> None:
        """Stop the automatic full cleanup of this process. Call it before the first page build."""
        young, middle, _ = gc.get_threshold()
        gc.set_threshold(young, middle, NO_AUTOMATIC_FULL_CLEANUP)
        self._size = UnknownSize.NEXT_CHECK

    @contextmanager
    def work(self) -> Generator[None]:
        """Mark a request or a page build. No cleanup starts at a quiet moment before it ends."""
        with self._lock:
            self._working += 1
        try:
            yield
        finally:
            with self._lock:
                self._working -= 1
                self._quiet_since = self.clock()

    def run_if_due(self) -> CleanupResult | None:
        """Clean at a quiet moment after some growth, or at the growth limit when no quiet moment came."""
        # New work waits for the lock, so a cleanup at a quiet moment never starts during a request.
        with self._lock:
            if self._size is UnknownSize.NOT_STARTED:
                return None
            quiet = self._working == 0 and self.clock() - self._quiet_since >= QUIET_SECONDS
            blocks = self.memory_blocks()
            if isinstance(self._size, UnknownSize):
                self._size = blocks
                return None
            if blocks < self._size * (QUIET_GROWTH if quiet else BUSY_GROWTH):
                return None
            started = self.clock()
            removed = gc.collect()
            self._size = self.memory_blocks()
            return CleanupResult(CleanupMoment.QUIET if quiet else CleanupMoment.BUSY,
                                 self.clock() - started, removed, self._size)


# Python has one memory cleanup for each process, so all page code uses this one.
PAGE_SERVER = FullCleanup()
