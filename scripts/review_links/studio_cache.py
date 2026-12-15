"""Keep the current and preceding Studio renders for refresh requests."""

from __future__ import annotations

import gzip
import html
import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import cached_property
from pathlib import Path
from typing import NotRequired, TypedDict
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import record_store
from scripts.production.staff import StaffSnapshot
from scripts.review_links import settings_page, studio_page

type ReadStamps = dict[Path, record_store.FileStamp]

# Cached reads can report a source without opening it.
_READ_EVENTS = frozenset(("open", "os.listdir", "os.scandir", "review_links.source"))


class _ReadCapture(threading.local):
    stamps: ReadStamps | None = None


_reads = _ReadCapture()
_hook_lock = threading.Lock()
_hook_installed = False
_NO_STAMP: record_store.FileStamp = (-1, -1, -1, -1, -1, -1)


def _record_read(event: str, args: tuple[object, ...]) -> None:
    """Stamp each file and folder that the recording thread reads, before it reads it."""
    stamps = _reads.stamps
    if stamps is None or event not in _READ_EVENTS or not args:
        return
    target = args[0]
    # Skip write-only files such as config read logs.
    if event == "open" and len(args) >= 3:
        flags = args[2]
        if isinstance(flags, int) and flags & os.O_ACCMODE == os.O_WRONLY:
            return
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


def source_stamps() -> ReadStamps | None:
    """Give the active capture for reads that only check a file stamp."""
    return _reads.stamps


@dataclass(frozen=True, eq=False)
class StudioInputs:
    """The render inputs that are not List files."""
    members: StaffSnapshot
    zone: ZoneInfo
    # The version of the published Review records, or empty while a render reads them from disk.
    reviews: str
    theme: settings_page.ThemeChoice

    def same(self, other: StudioInputs) -> bool:
        # A Review rebuild with no change keeps its version, so it leaves the kept page current.
        return (self.members == other.members and self.zone == other.zone and self.reviews == other.reviews
                and self.theme == other.theme)


@dataclass(frozen=True)
class PreviousStudioRender:
    etag: str
    body: bytes


class NoPreviousStudioRender(Enum):
    FIRST_RENDER = auto()


class NoStudioDelta(Enum):
    ROWS_UNAVAILABLE = auto()


@dataclass(frozen=True)
class StudioDelta:
    body: bytes
    gzip_body: bytes


class StudioDeltaPayload(TypedDict):
    base: str
    shell: str
    rows: str
    removed: tuple[str, ...]
    order: NotRequired[tuple[tuple[str, int], ...]]


_ROW_START = re.compile(rb'<tbody data-list-item data-key="([^"]+)"[^>]*>')
_ROW_END = b'</tbody>'
_ROW_ORDER = re.compile(rb' data-order="(\d+)"')
_ROW_REQUEST_AND_ORDER = re.compile(rb' data-(?:title-request|title-token|order)="[^"]*"')


@dataclass(frozen=True)
class StudioRow:
    markup: bytes
    order: int

    def content(self) -> bytes:
        # Title requests are fresh on each render. Order travels separately.
        start, end, content = self.markup.partition(b'>')
        return _ROW_REQUEST_AND_ORDER.sub(b'', start) + end + content


@dataclass(frozen=True)
class StudioListMarkup:
    shell: str
    rows: dict[str, StudioRow]


def _list_markup(body: bytes) -> StudioListMarkup | NoStudioDelta:
    start = body.find(b'<div data-list ')
    end = body.find(studio_page.LIST_END.encode(), start)
    table = body.find(studio_page.LIST_TABLE_START.encode(), start, end)
    if min(start, end, table) < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    header = body.find(b'</thead>', table, end)
    if header < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    first = header + len(b'</thead>')
    last = body.find(b'</table>', first, end)
    if last < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    rows: dict[str, StudioRow] = {}
    cursor = first
    while cursor < last:
        row = _ROW_START.match(body, cursor, last)
        if row is None:
            return NoStudioDelta.ROWS_UNAVAILABLE
        key = html.unescape(row[1].decode())
        order = _ROW_ORDER.search(body, cursor, row.end())
        closing = body.find(_ROW_END, row.end(), last)
        if key in rows or order is None or closing < 0:
            return NoStudioDelta.ROWS_UNAVAILABLE
        after = closing + len(_ROW_END)
        rows[key] = StudioRow(body[cursor:after], int(order[1]))
        cursor = after
    return StudioListMarkup((body[start:first] + body[last:end]).decode(), rows)


@dataclass(frozen=True)
class StudioPage:
    body: bytes
    gzip_body: bytes
    etag: str
    inputs: StudioInputs
    stamps: Mapping[Path, record_store.FileStamp]
    rendered_at: float
    render_seconds: float
    previous: PreviousStudioRender | NoPreviousStudioRender

    @cached_property
    def delta(self) -> StudioDelta | NoPreviousStudioRender | NoStudioDelta:
        """Keep the prepared change from the preceding render."""
        if isinstance(self.previous, NoPreviousStudioRender):
            return self.previous
        previous, current = _list_markup(self.previous.body), _list_markup(self.body)
        if isinstance(previous, NoStudioDelta) or isinstance(current, NoStudioDelta):
            return NoStudioDelta.ROWS_UNAVAILABLE
        changed = (row.markup for key, row in current.rows.items()
                   if key not in previous.rows or row.content() != previous.rows[key].content())
        payload: StudioDeltaPayload = {
            "base": self.previous.etag, "shell": current.shell, "rows": b''.join(changed).decode(),
            "removed": tuple(key for key in previous.rows if key not in current.rows),
        }
        order = tuple((key, row.order) for key, row in current.rows.items())
        if order != tuple((key, row.order) for key, row in previous.rows.items()):
            payload["order"] = order
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return StudioDelta(body, gzip.compress(body, compresslevel=1, mtime=0))


@dataclass
class _QuerySlot:
    read_at: float
    read_sequence: int = 0
    page: StudioPage | None = None
    rendering: Future[StudioPage] | None = None


# The query of the Studio page that opens without filters.
START_QUERY = ""

# A slot lives studio_cache_warm_minutes (5) after its last read, and each change renders every slot again.
# Real use on Dec 2 (03:22-11:30, test queries x= left out) peaked at 2 queries in a 5-minute window,
# with the start query. 8 keeps that peak with room, and caps a change at 8 renders (about 3 s CPU).
MAX_QUERY_SLOTS = 8


def clock_seconds() -> float:
    """A kept page is rendered again in the background after this age, so its clock text stays this new."""
    return conf.read("review_links").number("studio_cache_clock_seconds")


def warm_minutes() -> float:
    return conf.read("review_links").number("studio_cache_warm_minutes")


@dataclass
class StudioPageCache:
    """Serve the last render of each Studio query while its inputs and sources stay the same."""
    build: Callable[[str], bytes]
    inputs: Callable[[], StudioInputs]
    interval: float = 1.0
    # The live console renders the start query when it starts; a fixture server renders only the queries it reads.
    warm_start: bool = True
    # The live console writes one line for each render: its count, query, seconds, CPU seconds and cause (List 1104).
    report: Callable[[str], None] | None = field(default=None, kw_only=True)
    _renders: int = field(default=0, init=False)
    _read_sequence: int = field(default=0, init=False)
    _slots: dict[str, _QuerySlot] = field(default_factory=dict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread = field(init=False)
    _start_tried: float = field(default=-math.inf, init=False)

    def __post_init__(self) -> None:
        self._thread = threading.Thread(target=self._warm, name='studio-page', daemon=True)

    def start(self) -> None:
        """Render the start query now when warm_start is set, then keep each recently read query current."""
        self._thread.start()

    def close(self) -> None:
        """Stop the worker and wait for a render in progress, so that no render reads after the server closes."""
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(5)

    def read(self, query: str) -> StudioPage:
        """Return a current page. A write to a file that the render read makes the next read render again."""
        with self._lock:
            slot = self._read_slot(query)
        return self._page(query, slot, "read")

    def _read_slot(self, query: str) -> _QuerySlot:
        """Record a read while the caller holds the lock."""
        slot = self._slot(query)
        self._read_sequence += 1
        slot.read_sequence = self._read_sequence
        slot.read_at = time.monotonic()
        return slot

    def _slot(self, query: str) -> _QuerySlot:
        """Get or add a slot while the caller holds the lock."""
        if (slot := self._slots.get(query)) is not None:
            return slot
        self._trim_slots(MAX_QUERY_SLOTS - 1)
        slot = _QuerySlot(time.monotonic())
        self._slots[query] = slot
        return slot

    def _trim_slots(self, limit: int) -> None:
        """Drop the oldest eligible slots while the caller holds the lock."""
        while len(self._slots) > limit:
            oldest = min((key for key, slot in self._slots.items()
                          if key != START_QUERY and slot.rendering is None),
                         key=lambda key: self._slots[key].read_sequence, default=None)
            if oldest is None:
                return
            del self._slots[oldest]

    def current(self, page: StudioPage) -> bool:
        """A page is current while its inputs and the stamps of the files it read stay the same."""
        return page.inputs.same(self.inputs()) and all(
            record_store.file_stamp(path) == stamp for path, stamp in page.stamps.items())

    def _page(self, query: str, slot: _QuerySlot, cause: str) -> StudioPage:
        """Serve a current page, wait for a render in progress, or render. Each page is checked once.

        A background render of a current page does not hold back a read: the read gets the kept page.
        """
        checked: StudioPage | None = None
        while True:
            with self._lock:
                if cause == "read" and self._slots.get(query) is not slot:
                    slot = self._read_slot(query)
                kept, pending = slot.page, slot.rendering
            if kept is not None and kept is not checked:
                if self.current(kept):
                    return kept
                checked = kept
            if pending is not None:
                candidate = pending.result()
                if candidate is not checked and self.current(candidate):
                    return candidate
                checked = candidate
                continue
            owned: Future[StudioPage] = Future()
            with self._lock:
                # The slot can expire or be dropped during the page check.
                if self._slots.get(query) is not slot:
                    if cause == "change" and kept is not None:
                        return kept
                    continue
                claimed = slot.rendering is None and slot.page is kept
                if claimed:
                    slot.rendering = owned
            if claimed:
                return self._publish(slot, query, owned, cause)

    def _render_again(self, query: str, page: StudioPage) -> None:
        """Render a current page again for its clock text. Reads get the kept page until the new page is ready."""
        owned: Future[StudioPage] = Future()
        with self._lock:
            slot = self._slots.get(query)
            if slot is None or slot.page is not page or slot.rendering is not None:
                return
            slot.rendering = owned
        _ = self._publish(slot, query, owned, "clock")

    def _publish(self, slot: _QuerySlot, query: str, owned: Future[StudioPage], cause: str) -> StudioPage:
        try:
            inputs = self.inputs()
            started, cpu = time.monotonic(), time.thread_time()
            with recorded_reads() as stamps:
                body = self.build(query)
            body = settings_page.with_theme(body, inputs.theme)
            etag = f'W/"{uuid4().hex}"'
            marker = f'data-page-facts data-studio-etag="{html.escape(etag, quote=True)}"'
            body = body.replace(b'data-page-facts data-read-at=', f'{marker} data-read-at='.encode(), 1)
            kept = slot.page
            previous = (PreviousStudioRender(kept.etag, kept.body) if kept is not None
                        else NoPreviousStudioRender.FIRST_RENDER)
            page = StudioPage(body, gzip.compress(body, compresslevel=1, mtime=0), etag, inputs, stamps,
                              started, time.monotonic() - started, previous)
            if self.report is not None:
                cpu_seconds = time.thread_time() - cpu
                with self._lock:
                    self._renders += 1
                    count = self._renders
                shown = repr(query) if query else "the start query"
                seconds = page.render_seconds
                self.report(f"Studio render {count} of {shown}: {seconds:.2f} s, CPU {cpu_seconds:.2f} s ({cause})")
        except BaseException as error:
            with self._lock:
                slot.rendering = None
                self._trim_slots(MAX_QUERY_SLOTS)
            owned.set_exception(error)
            raise
        with self._lock:
            slot.rendering = None
            slot.page = page
            self._trim_slots(MAX_QUERY_SLOTS)
        owned.set_result(page)
        return page

    def _warm(self) -> None:
        """Render the start query, then render each recently read query again after a write or at its clock age."""
        last_failure = ''
        first = self.warm_start
        while not self._stop.is_set() and (first or not self._stop.wait(self.interval)):
            try:
                if first:
                    first = False
                    with self._lock:
                        _ = self._slot(START_QUERY)
                self._warm_once()
                last_failure = ''
            except Exception as error:
                failure = ' '.join(str(error).splitlines())
                if failure != last_failure:
                    logging.getLogger(__name__).warning('Studio page render: %s', failure)
                    last_failure = failure

    def _warm_once(self) -> None:
        with self._lock:
            # A pass with no query reads no settings.
            if not self._slots:
                return
        window, clock = warm_minutes() * 60, clock_seconds()
        now = time.monotonic()
        with self._lock:
            # The start query stays warm, so the first read after a quiet time finds its page.
            for query in [query for query, slot in self._slots.items()
                          if query != START_QUERY and now - slot.read_at > window and slot.rendering is None]:
                del self._slots[query]
            # A read query without a page failed its last read, and its next read tries again.
            pages = [(query, slot, slot.page) for query, slot in self._slots.items()
                     if slot.rendering is None and (slot.page is not None or query == START_QUERY)]
        for query, slot, page in pages:
            if self._stop.is_set():
                return
            if page is None:
                # A failed start render tries again at the clock age, not on each pass.
                if time.monotonic() - self._start_tried >= clock:
                    self._start_tried = time.monotonic()
                    _ = self._page(query, slot, "start")
            elif not self.current(page):
                _ = self._page(query, slot, "change")
            # Start early enough that the new page is ready when the kept page reaches its clock age.
            elif time.monotonic() - page.rendered_at + page.render_seconds + self.interval > clock:
                self._render_again(query, page)
