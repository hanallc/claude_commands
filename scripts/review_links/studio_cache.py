"""Keep the rendered Studio page, so a read does no render while its inputs stay the same."""

from __future__ import annotations

import gzip
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import record_store
from scripts.production.staff import StaffSnapshot
from scripts.review_links import list_page

type ReadStamps = dict[Path, record_store.FileStamp]

# Python raises these audit events before it opens a file or lists a folder.
_READ_EVENTS = frozenset(("open", "os.listdir", "os.scandir"))
_reads = threading.local()
_hook_lock = threading.Lock()
_hook_installed = False
_NO_STAMP: record_store.FileStamp = (-1, -1, -1, -1, -1, -1)


def _record_read(event: str, args: tuple[object, ...]) -> None:
    """Stamp each file and folder that the recording thread reads, before it reads it."""
    stamps = getattr(_reads, "stamps", None)
    if not isinstance(stamps, dict) or event not in _READ_EVENTS or not args:
        return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(target))
    if path not in stamps:
        try:
            stamps[path] = record_store.file_stamp(path)
        except OSError:
            # No file stamp matches this one, so a page with an unreadable source is not kept.
            stamps[path] = _NO_STAMP


def _install_hook() -> None:
    global _hook_installed
    with _hook_lock:
        if not _hook_installed:
            sys.addaudithook(_record_read)
            _hook_installed = True


@contextmanager
def recorded_reads() -> Generator[ReadStamps]:
    """Record the stamp of each file and folder that this thread reads in the block."""
    _install_hook()
    stamps: ReadStamps = {}
    _reads.stamps = stamps
    try:
        yield stamps
    finally:
        _reads.stamps = None


@dataclass(frozen=True, eq=False)
class StudioInputs:
    """The render inputs that are not List files."""
    members: StaffSnapshot
    zone: ZoneInfo
    reviews: list_page.ImmediateReviewRecords

    def same(self, other: StudioInputs) -> bool:
        # The Review cache publishes a new records object for each change.
        return self.members == other.members and self.zone == other.zone and self.reviews is other.reviews


@dataclass(frozen=True)
class StudioPage:
    body: bytes
    gzip_body: bytes
    inputs: StudioInputs
    stamps: Mapping[Path, record_store.FileStamp]
    rendered_at: float
    render_seconds: float


@dataclass
class _QuerySlot:
    read_at: float
    page: StudioPage | None = None
    rendering: Future[StudioPage] | None = None


def refresh_seconds() -> float:
    """A page is current for one browser refresh period, so the time on it stays as new as before."""
    return conf.read("review_links").number("page_refresh_seconds")


def warm_seconds() -> float:
    return conf.read("review_links").number("studio_cache_warm_seconds")


@dataclass
class StudioPageCache:
    """Serve each Studio query from its last render until a file it read, staff, zone or Review record changes."""
    build: Callable[[str], bytes]
    inputs: Callable[[], StudioInputs]
    interval: float = 1.0
    _slots: dict[str, _QuerySlot] = field(default_factory=dict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self._thread = threading.Thread(target=self._warm, name='studio-page', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def read(self, query: str) -> StudioPage:
        """Return a current page. A write to a file that the render read makes the next read render again."""
        with self._lock:
            self._slots.setdefault(query, _QuerySlot(time.monotonic())).read_at = time.monotonic()
        return self._page(query)

    def _current(self, page: StudioPage, *, ahead: float = 0.0) -> bool:
        # The age counts from the render start, because the render reads each input after that time.
        return (time.monotonic() - page.rendered_at + ahead <= refresh_seconds() and page.inputs.same(self.inputs())
                and all(record_store.file_stamp(path) == stamp for path, stamp in page.stamps.items()))

    def _page(self, query: str) -> StudioPage:
        """Serve a current page, wait for a render in progress, or render. Each page is checked once."""
        checked: StudioPage | None = None
        while True:
            owned: Future[StudioPage] = Future()
            with self._lock:
                slot = self._slots.setdefault(query, _QuerySlot(time.monotonic()))
                kept, pending = slot.page, slot.rendering
                if pending is None and (kept is None or kept is checked):
                    slot.rendering = owned
            if pending is not None:
                candidate = pending.result()
            elif kept is None or kept is checked:
                return self._publish(slot, query, owned)
            else:
                candidate = kept
            if self._current(candidate):
                return candidate
            checked = candidate

    def _publish(self, slot: _QuerySlot, query: str, owned: Future[StudioPage]) -> StudioPage:
        try:
            inputs = self.inputs()
            started = time.monotonic()
            with recorded_reads() as stamps:
                body = self.build(query)
            page = StudioPage(body, gzip.compress(body, compresslevel=1, mtime=0), inputs, stamps,
                              started, time.monotonic() - started)
        except BaseException as error:
            with self._lock:
                slot.rendering = None
            owned.set_exception(error)
            raise
        with self._lock:
            slot.rendering = None
            slot.page = page
        owned.set_result(page)
        return page

    def _warm(self) -> None:
        """Render each recently read query again before a reader needs it."""
        last_failure = ''
        while not self._stop.wait(self.interval):
            try:
                window = warm_seconds()
                now = time.monotonic()
                with self._lock:
                    for query in [query for query, slot in self._slots.items()
                                  if now - slot.read_at > window and slot.rendering is None]:
                        del self._slots[query]
                    # A query without a page failed its last read, and its next read tries again.
                    pages = [(query, page) for query, slot in self._slots.items()
                             if slot.rendering is None and (page := slot.page) is not None]
                for query, page in pages:
                    # Start early enough that the new page is ready before the old page expires.
                    if not self._current(page, ahead=page.render_seconds + self.interval):
                        _ = self._page(query)
                last_failure = ''
            except Exception as error:
                failure = ' '.join(str(error).splitlines())
                if failure != last_failure:
                    logging.getLogger(__name__).warning('Studio page render: %s', failure)
                    last_failure = failure
