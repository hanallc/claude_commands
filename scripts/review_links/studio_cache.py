"""Keep the rendered Studio page, so a read does no render while its inputs stay the same."""

from __future__ import annotations

import gzip
import logging
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import override
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import record_store, staff
from scripts.review_links import list_page


class StampedSources(record_store.RecordReadFailures):
    """Stamp each List source when the render names it, before the render reads it."""

    def __init__(self) -> None:
        super().__init__()
        self.stamps: dict[Path, record_store.FileStamp] = {}

    @override
    def append(self, path: Path) -> None:
        _ = self.stamps.setdefault(path, record_store.file_stamp(path))
        super().append(path)


@dataclass(frozen=True, eq=False)
class StudioInputs:
    """The render inputs that are not List files."""
    members: staff.StaffSnapshot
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
    """Serve each Studio query from its last render until a List file, staff, zone or Review record changes."""
    build: Callable[[str, StampedSources], bytes]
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
        """Return a current page. A List write makes the next read render again."""
        with self._lock:
            slot = self._slots.setdefault(query, _QuerySlot(time.monotonic()))
            slot.read_at = time.monotonic()
            page = slot.page
        if page is not None and self._current(page):
            return page
        return self._render(query)

    def _current(self, page: StudioPage, *, ahead: float = 0.0) -> bool:
        # The age counts from the render start, because the render reads each input after that time.
        return (time.monotonic() - page.rendered_at + ahead <= refresh_seconds() and page.inputs.same(self.inputs())
                and all(record_store.file_stamp(path) == stamp for path, stamp in page.stamps.items()))

    def _render(self, query: str) -> StudioPage:
        while True:
            owned: Future[StudioPage] = Future()
            with self._lock:
                slot = self._slots.setdefault(query, _QuerySlot(time.monotonic()))
                pending = slot.rendering
                if pending is None:
                    slot.rendering = owned
            if pending is None:
                return self._publish(slot, query, owned)
            page = pending.result()
            if self._current(page):
                return page

    def _publish(self, slot: _QuerySlot, query: str, owned: Future[StudioPage]) -> StudioPage:
        try:
            inputs = self.inputs()
            sources = StampedSources()
            started = time.monotonic()
            body = self.build(query, sources)
            page = StudioPage(body, gzip.compress(body, compresslevel=1, mtime=0), inputs, sources.stamps,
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
                        _ = self._render(query)
                last_failure = ''
            except Exception as error:
                failure = ' '.join(str(error).splitlines())
                if failure != last_failure:
                    logging.getLogger(__name__).warning('Studio page render: %s', failure)
                    last_failure = failure
