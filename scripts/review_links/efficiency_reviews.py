"""Keep the Review page's log and mark for each efficiency in one file beside its ledger.

The file holds only what the ledger line has no room for, keyed by the E<n> id:
the log, the mark that sets the item's turn, and its Waiting reason.
It never holds a copy of the ledger line.
"""
from __future__ import annotations

import json
from importlib import import_module
import logging
import os
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import list_records, list_settings, new_records, record_store
from scripts.review_links import review_events
from scripts.review_links.review_events import MarkChange, NoMark, ReviewLog, ReviewMark, StoredReviewLog


class StoredReview(TypedDict):
    log: list[StoredReviewLog]
    mark: NotRequired[str]
    waiting_why: NotRequired[str]


@dataclass(frozen=True)
class EfficiencyReview:
    log: tuple[ReviewLog, ...] = ()
    mark: ReviewMark | NoMark = NoMark()
    waiting_why: str = ''


EFFICIENCY_LINE = re.compile(r'^- \d{4}-\d\d-\d\d(?:-[a-z]+)? (?P<head>.*?) — (?P<status>.*)$')
EFFICIENCY_OUTCOME = re.compile(
    r' — (?=(?:proposed|deferred|accepted|declined|no proposal)\b'
    + r'|(?:done|relayed)(?: \d{4}-\d\d-\d\d\b|$))')


def split_efficiency_line(line: str) -> tuple[str, str, str]:
    """Find the first outcome after the candidate title."""
    match = EFFICIENCY_OUTCOME.search(line)
    if match is None:
        return line.partition(' — ')
    return line[:match.start()], match[0], line[match.end():]


def efficiency_words(head: str) -> str:
    """Return the scope and title after the night, which can have a suffix."""
    return head.split(' ', 2)[-1]


class EfficiencyLedgerRow(NamedTuple):
    line_number: int
    offset: int
    size: int
    outcome: str


EFFICIENCY_INDEX = 'efficiency-ledger-rows-v2'


def _saved_efficiency_rows(path: Path, revision: record_store.FileStamp
                          ) -> tuple[EfficiencyLedgerRow, ...] | record_store.ReviewSourceIndex:
    saved = record_store.load_review_source_index(path, EFFICIENCY_INDEX, revision)
    if isinstance(saved, record_store.ReviewSourceIndex):
        return saved
    rows: list[EfficiencyLedgerRow] = []
    previous_index, previous_end = -1, 0
    for row in saved:
        if not isinstance(row, list) or len(cast(list[object], row)) != 4:
            return record_store.ReviewSourceIndex.ABSENT
        index, offset, size, outcome = cast(list[object], row)
        if (not isinstance(index, int) or index <= previous_index or not isinstance(offset, int)
                or not isinstance(size, int) or not 0 <= previous_end <= offset < offset + size <= revision[3]
                or not isinstance(outcome, str)):
            return record_store.ReviewSourceIndex.ABSENT
        rows.append(EfficiencyLedgerRow(index, offset, size, outcome))
        previous_index, previous_end = index, offset + size
    return tuple(rows)


@record_store.newest_revision
def efficiency_ledger_index(path: Path, revision: record_store.FileStamp) -> tuple[EfficiencyLedgerRow, ...]:
    """Index candidate rows and retain their original line numbers."""
    saved = _saved_efficiency_rows(path, revision)
    if isinstance(saved, tuple):
        return saved
    rows: list[EfficiencyLedgerRow] = []
    offset = 0
    index = 0
    with path.open('rb') as source:
        for data in source:
            for line in data.decode('utf-8').splitlines(keepends=True):
                size = len(line.encode('utf-8'))
                words = line.splitlines()[0]
                if EFFICIENCY_LINE.match(words):
                    result = split_efficiency_line(words)[2]
                    # The state rule needs only the outcome, without the explanation.
                    outcome = result.split(maxsplit=1)[0] if result else ''
                    rows.append(EfficiencyLedgerRow(index, offset, size, outcome))
                offset += size
                index += 1
        if record_store.stat_stamp(os.fstat(source.fileno())) != revision or record_store.file_stamp(path) != revision:
            raise record_store.ReviewSourceRevisionChanged(f'The ledger changed during indexing: {path}')
    record_store.save_review_source_index(path, EFFICIENCY_INDEX, revision, rows)
    return tuple(rows)

def path(ledger: Path) -> Path:
    return ledger.with_name(ledger.stem+'.review.json')


_held_ledger_locks: ContextVar[frozenset[Path]] = ContextVar('held_ledger_locks', default=frozenset())


@contextmanager
def improvement_ledger_lock(ledger: Path, *, check: Callable[[], object] | None = None) -> Generator[None]:
    """Serialize ledger writes and check the revision under the lock."""
    lock = path(ledger).with_suffix('.lock').resolve()
    held = _held_ledger_locks.get()
    lock.parent.mkdir(parents=True, exist_ok=True)
    with (nullcontext() if lock in held else file_lock.exclusive(lock)):
        token = _held_ledger_locks.set(held | {lock})
        try:
            if check is not None:
                _ = check()
            yield
        finally:
            _held_ledger_locks.reset(token)



@contextmanager
def ledger_lock(ledger: Path, *, check: Callable[[], object] | None = None) -> Generator[None]:
    """Publish the index when an Efficiency writer changes the ledger."""
    if list_settings.is_moved(list_settings.Family.EFFICIENCY):
        if check is not None:
            _ = check()
        yield
        return
    with improvement_ledger_lock(ledger, check=check):
        try:
            before = record_store.file_stamp(ledger)
        except OSError:
            before = record_store.MISSING_STAMP
        yield
        try:
            revision = record_store.file_stamp(ledger)
            if revision != before and revision != record_store.MISSING_STAMP:
                _ = efficiency_ledger_index(ledger, revision)
        except (OSError, UnicodeError):
            # A ledger write can succeed when the index folder is unavailable.
            pass

def stored_reviews(target: Path) -> dict[str, object]:
    try:
        stored = cast(object, json.loads(target.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return {}
    if not isinstance(stored, dict):
        raise ValueError('Expected an object of efficiency reviews.')
    return cast(dict[str, object], stored)


def decode(entry: object) -> EfficiencyReview:
    entry = cast(StoredReview, entry)
    log = review_events.from_rows(entry['log'])
    for event in log:
        _ = event.who.encode('utf-8'), event.words.encode('utf-8')
    return EfficiencyReview(log, ReviewMark(entry['mark']) if 'mark' in entry else NoMark(),
                            review_events.waiting_why(entry.get('waiting_why', '')))


def read(ledger: Path, sources: list[Path] | None = None, *,
         skipped: Callable[[Path, str, Exception], None] | None = None) -> dict[str, EfficiencyReview]:
    target = path(ledger)
    if sources is not None:
        sources.append(target)
    reviews: dict[str, EfficiencyReview] = {}
    for identity, entry in stored_reviews(target).items():
        try:
            reviews[identity] = decode(entry)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            if skipped is not None:
                skipped(target, identity, error)
            else:
                logging.getLogger(__name__).warning('Review source %s (%s): %s', target, identity, error)
    return reviews


def item_review(item: list_records.ListItem, key: str, details: new_records.EfficiencyDetails) -> EfficiencyReview:
    events = tuple(ReviewLog(entry.asked_at, str(entry.asker), entry.question)
                   for entry in item.filed_exchanges if entry.source_key == key
                   and entry.exchange_id.startswith("efficiency-") and isinstance(entry.asked_at, datetime))
    mark = ReviewMark(details["review_mark"]) if "review_mark" in details else NoMark()
    return EfficiencyReview(events, mark, details.get("waiting_why", ""))


def record(ledger: Path, identity: str, words: str | tuple[str, ...], change: MarkChange, who: str = 'nate',
           *, check: Callable[[], object] | None = None, waiting_why: str = '',
           check_state: Callable[[], None] = lambda: None) -> bool:
    """Append one log line and change the mark. Returns False for an exact repeat."""
    reason = review_events.require_waiting_why(waiting_why) if change == ReviewMark.WAITING or waiting_why else ''

    def update(before: EfficiencyReview) -> EfficiencyReview:
        if check is not None:
            _ = check()
        check_state()
        log = before.log
        for line in (words,) if isinstance(words, str) else words:
            log = review_events.append(log, ReviewLog(datetime.now(timezone.utc), who, line))
        return EfficiencyReview(log, review_events.changed_mark(before.mark, change), reason or before.waiting_why)

    if list_settings.is_moved(list_settings.Family.EFFICIENCY):
        save = cast(Callable[[Path, str, Callable[[EfficiencyReview], EfficiencyReview], bool], bool],
                    import_module("scripts.nightly_review.candidates").save_review)
        return save(ledger, identity, update, who == "filer" and isinstance(words, str) and words.startswith("Deferred: "))
    target = path(ledger)
    with ledger_lock(ledger):
        stored = stored_reviews(target)
        before = decode(stored[identity]) if identity in stored else EfficiencyReview()
        after = update(before)
        if after == before:
            return False
        entry: StoredReview = {'log': review_events.rows(after.log)}
        if isinstance(after.mark, ReviewMark):
            entry['mark'] = after.mark.value
        if after.waiting_why:
            entry['waiting_why'] = after.waiting_why
        stored[identity] = entry
        write_text_atomic(target, json.dumps(stored, indent=1)+'\n')
        return True
