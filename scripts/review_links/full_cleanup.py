"""Run the memory cleanups of the page server that read many objects.

A cleanup of Python stops each thread while it reads its objects. A read of each object of the page server takes about
half a second, and it finds almost no garbage. So the usual cleanup here reads only the objects that came after the last
one: `gc.freeze` puts each object that stays out of the next cleanup. An object with no reference still goes away at
once. A loop of old objects stays until a full read. The smallest cleanups stay automatic.
"""
from __future__ import annotations

import gc
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum

# Python starts a full cleanup when the count of smaller cleanups passes this limit. The largest C int means never.
NO_AUTOMATIC_FULL_CLEANUP = 2**31 - 1
# A page polls every 15 seconds, so this wait finds several quiet moments each minute.
QUIET_SECONDS = 2.0
# With no quiet moment, read the new objects this long after the first new work, so that each read is short.
BUSY_SECONDS = 5.0
# With no request for this time, no page is open.
NO_PAGE_SECONDS = 60.0
# The size with the first pages is the base of each growth. With no quiet moment, read it this long after the start.
FIRST_PAGES_SECONDS = 60.0
# With no page open, read each object only after this growth: a server that leaves no loops has nothing to remove.
FULL_GROWTH = 1.1
# At this growth, read each object also while a page is open, so the memory has a limit.
LIMIT_GROWTH = 2.0
# A cleanup of new objects that takes this long gets its own journal line. The others share one line each hour.
SLOW_SECONDS = 0.1
REPORT_SECONDS = 3600.0


class CleanupKind(Enum):
    QUIET = "cleanup of the new objects at a quiet moment"
    BUSY = "cleanup of the new objects with no quiet moment"
    NO_PAGE = "full cleanup with no page open"
    LIMIT = "full cleanup at the memory limit"

    @property
    def is_full(self) -> bool:
        return self in (CleanupKind.NO_PAGE, CleanupKind.LIMIT)


class UnknownSize(Enum):
    """There is no size to compare with yet."""
    NOT_STARTED = "not started"
    FIRST_PAGES = "the first pages are not built"


@dataclass(frozen=True)
class CleanupResult:
    kind: CleanupKind
    seconds: float
    removed: int
    objects: int

    def text(self) -> str:
        return (f"{self.kind.value}: {self.seconds:.2f} s, "
                f"{self.removed} objects removed, {self.objects} memory blocks stay")


@dataclass
class ShortCleanups:
    """The cleanups of new objects that share one journal line."""
    since: float
    count: int = 0
    seconds: float = 0.0
    longest: float = 0.0
    removed: int = 0

    def add(self, result: CleanupResult) -> None:
        self.count += 1
        self.seconds += result.seconds
        self.longest = max(self.longest, result.seconds)
        self.removed += result.removed

    def text(self, now: float) -> str:
        return (f"{self.count} cleanups of the new objects in {(now - self.since) / 60:.0f} minutes: "
                f"{self.seconds:.2f} s together, longest {self.longest:.3f} s, {self.removed} objects removed")


@dataclass
class PageCleanup:
    """Count the requests and page builds in progress, and choose the moment and the size of each cleanup."""
    clock: Callable[[], float] = time.monotonic
    memory_blocks: Callable[[], int] = sys.getallocatedblocks
    _size: int | UnknownSize = field(default=UnknownSize.NOT_STARTED, init=False)
    _working: int = field(default=0, init=False)
    _has_new_work: bool = field(default=False, init=False)
    _started: float = field(default=0.0, init=False)
    _quiet_since: float = field(default=0.0, init=False)
    _last_request: float = field(default=0.0, init=False)
    _clean_since: float = field(default=0.0, init=False)
    _short: ShortCleanups = field(default_factory=lambda: ShortCleanups(0.0), init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def start(self) -> None:
        """Stop the automatic full cleanup of this process. Call it before the first page build."""
        young, middle, _ = gc.get_threshold()
        gc.set_threshold(young, middle, NO_AUTOMATIC_FULL_CLEANUP)
        gc.freeze()
        now = self.clock()
        self._started = self._quiet_since = self._last_request = self._clean_since = now
        self._short = ShortCleanups(now)
        self._size = UnknownSize.FIRST_PAGES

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
                self._has_new_work = True
                self._quiet_since = self.clock()

    @contextmanager
    def request(self) -> Generator[None]:
        """Mark a request, which shows that a page can be open."""
        try:
            with self.work():
                yield
        finally:
            with self._lock:
                self._last_request = self.clock()

    def _due(self, now: float, blocks: int) -> CleanupKind | None:
        quiet = self._working == 0 and now - self._quiet_since >= QUIET_SECONDS
        if isinstance(self._size, int):
            if blocks >= self._size * LIMIT_GROWTH:
                return CleanupKind.LIMIT
            if quiet and now - self._last_request >= NO_PAGE_SECONDS and blocks >= self._size * FULL_GROWTH:
                return CleanupKind.NO_PAGE
        if quiet:
            return CleanupKind.QUIET if self._has_new_work else None
        return CleanupKind.BUSY if now - self._clean_since >= BUSY_SECONDS else None

    def run_if_due(self) -> CleanupResult | None:
        """Read the new objects after some work, or each object when the memory grew."""
        # New work waits for the lock, so a cleanup at a quiet moment never starts during a request.
        with self._lock:
            if self._size is UnknownSize.NOT_STARTED:
                return None
            started = self.clock()
            kind = self._due(started, self.memory_blocks())
            if kind is None:
                if self._working == 0 and not self._has_new_work:
                    self._clean_since = started
                return None
            if kind.is_full:
                gc.unfreeze()
            removed = gc.collect()
            gc.freeze()
            blocks = self.memory_blocks()
            self._clean_since = self.clock()
            self._has_new_work = self._working > 0
            has_first_pages = kind is CleanupKind.QUIET or started - self._started >= FIRST_PAGES_SECONDS
            if kind.is_full or self._size is UnknownSize.FIRST_PAGES and has_first_pages:
                self._size = blocks
            return CleanupResult(kind, self._clean_since - started, removed, blocks)

    def journal_lines(self, result: CleanupResult) -> list[str]:
        """Return a line for a full or slow cleanup, and one line each hour for the short ones."""
        lines: list[str] = []
        if result.kind.is_full or result.seconds >= SLOW_SECONDS:
            lines.append(result.text())
        if not result.kind.is_full:
            self._short.add(result)
        now = self.clock()
        if self._short.count and (result.kind.is_full or now - self._short.since >= REPORT_SECONDS):
            lines.append(self._short.text(now))
            self._short = ShortCleanups(now)
        return lines


# Python has one memory cleanup for each process, so all page code uses this one.
PAGE_SERVER = PageCleanup()
