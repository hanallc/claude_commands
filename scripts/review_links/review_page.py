"""Show Review items from their native stores in one table."""
from __future__ import annotations

import html
import hashlib
import gzip
import threading
import logging
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
import json
import re
import secrets
import time
from datetime import datetime
from enum import Enum
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from functools import cache, cached_property, partial
from importlib import import_module
from itertools import chain
from pathlib import Path
from types import MappingProxyType
from typing import Literal, NamedTuple, NewType, NotRequired, TypedDict, cast, override
from urllib.parse import parse_qs, parse_qsl, urlencode
from weakref import ref
from zoneinfo import ZoneInfo

from scripts.list_stop import admission

from scripts.production.list_destination import ListDestination
from scripts.production import list_records
from scripts.lib import conf
from scripts.for_you.action import ActionStore, REVIEW_PATH
from scripts.lib.user_zone import user_zone
from scripts.production import change_review, change_routing, item_changes, investigation, proposal_issue, proposals_table
from scripts.production import delivery_state, list_exchange, producer_map, record_store, staff, the_list, update_registration
from scripts.production.issues import source_paths
from scripts.production.production_doc import Refusal as ProductionRefusal
from scripts.production.record_store import FileStamp, state_root
from scripts.lib import urgency
from scripts.review_links import family_routes, item_details
from scripts.review_links import card_links, change_browser, change_page, console, for_you, full_cleanup, item_links, page_frame, page_version, record_table
from scripts.review_links.for_you_page import REFUSAL_STYLE, refusal_content
from scripts.nightly_review import candidates
from scripts.review_links import answer_sources, efficiency_reviews, image_store, pasted_image, reply_proofs, review_items, review_link
from scripts.review_links import new_item_dialog, review_submissions
from scripts.review_links import question_path, question_record, review_actions, review_events, review_save_bug, send_hold, settings_page, staff_names
from scripts.review_links.start_order import StartJob
from scripts.review_links.start_steps import StartSteps, end_build_step as record_build_step, review_build_steps
from scripts.review_links.studio_cache import PageReaders, SourceWatch, StampPolling
from scripts.review_links.review_items import ReviewItem, ReviewSourceStamps, ReviewState, ReviewType, guard_source
from scripts.review_links.review_items import source_stamp as source_stamp

PAGE_PATH = REVIEW_PATH
SNAPSHOT_WAIT_SECONDS = 15
DELIVERY_RESULT_HEADER = send_hold.REVIEW_DELIVERY_RESULT_HEADER
STUDIO_ANSWER_RECEIPT = 'studio-answer'
SAVE_FAILURE_PATH = '/console/review-save-failure'
SAVE_ATTEMPT_HEADER = 'X-Review-Save-Attempt'
NEW_ITEM_PATH = new_item_dialog.STUDIO_NEW_ITEM_PATH
ATTACHMENT_PATH = '/console/review/attachment'
SAVED_ATTACHMENT_PATH = '/console/attachment'
ASK_FOLLOW_UP_LABEL = 'Ask a follow-up'
HEADERS = ('Id', 'Type', 'Owner', 'Item', 'State', 'Age')
CARD_COLUMNS = ('<colgroup><col style="width:17%"><col style="width:13%"><col style="width:14%">'
                '<col style="width:37%"><col style="width:12%"><col style="width:7%"></colgroup>')
TYPES = tuple(ReviewType)
WIRE_TYPES = tuple(kind for kind in TYPES if kind != ReviewType.RESPONSE)
LEGACY_ITEM_TYPES = {'change': (ReviewType.CHANGE,), 'investigation': review_items.INVESTIGATION_TYPES}


def shows_on_review(record: ReviewType | ReviewItem) -> bool:
    kind = record.type if isinstance(record, ReviewItem) else record
    return kind not in (ReviewType.INVESTIGATION, ReviewType.PROPOSAL, ReviewType.EFFICIENCY)


TYPE_CHIPS = tuple(kind for kind in TYPES if shows_on_review(kind)
                   and kind not in (*review_items.QUESTION_TYPES, ReviewType.BUG, ReviewType.CHANGE))
ICONS = {ReviewType.QUESTION: 'circle-help', ReviewType.CHANGE: 'diff', ReviewType.INVESTIGATION: 'microscope',
         ReviewType.PROPOSAL: 'lamp', ReviewType.EFFICIENCY: 'zap', ReviewType.BUG: 'bug', ReviewType.RESPONSE: 'inbox'}
INDEX_STATES = (ReviewState.OPEN, ReviewState.WAITING, ReviewState.VALIDATING, ReviewState.DONE)
SHOWS = (('all', 'All'), ('open', 'Open'), (ReviewState.DONE, 'Done'))
SHOW_VALUES = tuple(value for value, _ in SHOWS)
SHOW_CHIPS = tuple(record_table.Chip(value, label) for value, label in SHOWS)
LABELS = {ReviewType.QUESTION: 'Questions', ReviewType.CHANGE: 'Changes',
          ReviewType.RESPONSE: 'Answers'}
FRONT_MATTER = re.compile(r'\A\ufeff?---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)', re.DOTALL)
CARD_ERROR = b'<p role="status" data-review-card-unavailable>This card is not available.</p>'
NO_SEND_RECEIVERS: Mapping[str, page_frame.SendReceiver] = MappingProxyType({})
NO_LINKED_CHANGE_KEYS: frozenset[str] = frozenset()
REVIEW_REVISION_CHANGED = 'this item changed while Review was open.'
REVIEW_DRAFT_CHOICE_CHANGED = 'this item changed. Open the card to choose again.'


class ReviewBodyView(Enum):
    TABLE = 'table'
    CARD = 'card'
    STUDIO_QUESTION = 'studio-question'
    STUDIO_INLINE = 'studio-inline'
    LIST_HISTORY = 'list-history'


ListReviewCopy = NewType('ListReviewCopy', str)


class ListReviewCopySelection(Enum):
    BY_KEY = 'Use the Review card for this key.'


type LinkedCardSelection = ListReviewCopy | ListReviewCopySelection | ReviewItem


@dataclass(frozen=True)
class ListReportReview:
    """Select the Investigation that supplied a List report."""
    key: str
    submission_scope: str


type ListReviewKey = str | ListReportReview


def review_key(key: ListReviewKey) -> str:
    return key if isinstance(key, str) else key.key


def report_review_source(item: ReviewItem) -> ListReportReview | list_records.NoReportScope:
    source = item.source
    if isinstance(source, review_items.InvestigationSource) and source.record.submission_scope:
        return ListReportReview(item.key, source.record.submission_scope)
    return list_records.NoReportScope.NATIVE_RECORD


@dataclass(frozen=True)
class ListReviewKeys:
    """The Review links that one set of List rows needs."""
    open: frozenset[ListReviewKey]
    closed: frozenset[ListReviewKey]

    @classmethod
    def for_items(cls, items: Iterable[list_records.ListItem], *, original_question: str | None = None) -> ListReviewKeys:
        return cls.for_list_links((item, original_question) for item in items)

    @classmethod
    def for_list_links(cls, rows: Iterable[tuple[list_records.ListItem, str | None]]) -> ListReviewKeys:
        open_keys: set[ListReviewKey] = set()
        closed_keys: set[ListReviewKey] = set()
        for item, original_question in rows:
            keys = closed_keys if item.state is list_records.ItemState.CLOSED else open_keys
            scoped: dict[str, set[ListReportReview]] = {}
            for report in list_records.item_reports(item):
                key = report.evidence_key
                if report.submission_scope and key.startswith('investigation/'):
                    scoped.setdefault(key, set()).add(ListReportReview(key, report.submission_scope))
            for key in review_detail_keys(item, original_question=original_question):
                if key in scoped:
                    keys.update(scoped[key])
                else:
                    keys.add(key)
        return cls(frozenset(open_keys), frozenset(closed_keys))

    @property
    def all(self) -> frozenset[ListReviewKey]:
        return self.open | self.closed


@dataclass(frozen=True)
class ListReviewLink:
    """The source that an individual List link names."""
    key: str
    copy: ListReviewCopy


class ListReviewReadMode(Enum):
    PUBLISHED_ONLY = 'Use the published lookup for this response.'
    FILL_MISSING = 'Read the links that the publication does not cover.'


class StudioReportView(Enum):
    PAGE = 'page'
    LINKED_CARD = 'linked-card'


class CardSurface(Enum):
    REVIEW = 'review'
    STUDIO_LINKED = 'studio-linked'
    STUDIO_REPORT = 'studio-report'


class OpenStudioReport(Exception):
    def __init__(self, url: str):
        super().__init__(url)
        self.url: str = url


class NoStudioQuestion(Enum):
    ABSENT = 'absent'


def studio_question_open(item: ReviewItem) -> bool:
    handoff = item.exchange_handoff
    return (isinstance(item.source, review_items.QuestionSource)
            and isinstance(handoff, review_items.FiledReviewExchange)
            and handoff.open_staff_question and 'answer' in item.actions)


def studio_question_at(item: ReviewItem, studio_item: str) -> bool:
    handoff = item.exchange_handoff
    return (isinstance(handoff, review_items.FiledReviewExchange) and studio_question_open(item)
            and studio_item == f'{handoff.destination.keeper}/L{handoff.destination.number}')


def list_review_copy(item: ReviewItem) -> ListReviewCopy:
    """Identify the source that supplies this List link."""
    return list_review_copy_at(item.key, review_items.source_path(item))


def list_review_copy_at(key: str, path: Path) -> ListReviewCopy:
    return ListReviewCopy(hashlib.sha256(repr((key, record_store.live_list_folder(path))).encode()).hexdigest()[:20])


def card_url(key: str, *, studio_question: bool = False) -> str:
    values = {'body': key, 'view': ReviewBodyView.CARD.value}
    if studio_question:
        values['from'] = 'studio-question'
    return PAGE_PATH + '?' + urlencode(values)


class ReviewIndexEntry(TypedDict):
    """Filter and column values for one Review item, without its body."""
    key: str
    id: str
    type: ReviewType
    owner: str
    sourceOwner: str
    ownerName: str
    title: str
    state: ReviewState
    # These are 0 and empty for a change with no date.
    filed: int
    updated: str
    hiddenUntil: float
    sourceName: str
    ownerHtml: str
    sourceHtml: str
    urgency: str
    handoff: NotRequired[tuple[str, str]]
    waitingWhy: NotRequired[str]
    unreadAnswer: NotRequired[bool]
    answering: NotRequired[bool]
    answerFollowup: NotRequired[bool]


MOVED_CHANGE_REVISION = "moved-"


def record_revision(item: ReviewItem, assets: Mapping[str, str],
                    members: staff.StaffSnapshot | staff_names.NameReading = staff_names.NameReading.CURRENT, *,
                    question_route: change_browser.QuestionRoute | change_browser.QuestionRouteReading =
                        change_browser.QuestionRouteReading.RESOLVE,
                    studio_target: review_actions.StudioQuestionTarget | NoStudioQuestion = NoStudioQuestion.ABSENT) -> str:
    """Identify the complete retained record and its displayed assets."""
    source = item.source
    if isinstance(record_store.list_view().backup, Path):
        live = record_store.live_list_folder(review_items.source_path(item))
        if isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
            source = replace(source, record=replace(source.record, path=live))
        elif isinstance(source, review_items.ProposalSource):
            source = replace(source, record=source.record._replace(path=live))
        elif isinstance(source, (review_items.InvestigationSource, review_items.ColdQuestionSource)):
            source = replace(source, path=live)
        item = replace(item, source=source)
    if isinstance(source, review_items.ChangeSource):
        # A verdict follows the current production. The form checks any named recipient separately.
        record = (source.path, source.row, source.slots, item.times.later)
        if item.state == ReviewState.VALIDATING:
            record = (record, item.owner, source.validators)
    elif isinstance(source, review_items.QuestionSource):
        if isinstance(members, staff_names.NameReading):
            members = staff.snapshot()
        if question_route is change_browser.QuestionRouteReading.RESOLVE:
            question_route = change_browser.shown_question_route(source.record, members)
        route = (question_route.revision if isinstance(question_route, change_browser.QuestionRoute) else
                 (question_route, change_browser.receiver_names(members, (source.record.owner,))))
        record = (item, route, studio_target.owner) if isinstance(studio_target, review_actions.StudioQuestionTarget) else (item, route)
    else:
        record = item
    retained = (record, assets.get(item.key, ''), assets.get('image:'+item.key, ''),
                assets.get('submission:'+item.key, ''))
    revision = hashlib.sha256(repr(retained).encode()).hexdigest()[:16]
    if isinstance(source, review_items.ChangeSource) and item_changes.moved():
        return MOVED_CHANGE_REVISION + revision
    return revision


def change_revision_matches(item: ReviewItem, revision: str, revise: Callable[[ReviewItem], str]) -> bool:
    """Accept a form from before a save of another row added an empty last column to the table."""
    while revise(item) != revision:
        source = item.source
        if not isinstance(source, review_items.ChangeSource):
            return False
        row = dict(source.row)
        if not row or row.popitem()[1]:
            return False
        item = replace(item, source=replace(source, row=row))
    return True


def _matches_feedback_retry(item: ReviewItem, assets: Mapping[str, str], revision: str, token: str, words: str,
                            members: staff.StaffSnapshot) -> bool:
    """Check the revision before the interrupted Send added its log entry."""
    source = item.source
    if not isinstance(source, review_items.ChangeSource) or item.state != ReviewState.OPEN:
        return False
    request_id = change_page.feedback_request_id(token, source.row, words, source.slots)
    log = review_events.decode(source.row.get('Review log', ''))
    if not log or log[-1].feedback_request_id != request_id:
        return False
    row = dict(source.row)
    previous = log[:-1]
    row['Review log'] = review_events.encode(previous) if previous else ''
    return change_revision_matches(replace(item, source=replace(source, row=row)), revision,
                                   lambda form: record_revision(form, assets, members))


def listed_in_review(item: ReviewItem) -> bool:
    return shows_on_review(item) and item.type != ReviewType.CHANGE and not review_items.on_list(item)


def filter_index(records: list[ReviewItem], members: staff.StaffSnapshot) -> list[ReviewIndexEntry]:
    """Build the index for the filters and columns."""
    names = staff_names.StaffNames(members)
    zone = user_zone()
    return [card_entry(item, members, names, zone) for item in records
            if item.state != ReviewState.DONE and listed_in_review(item)]


def index_json(entries: list[ReviewIndexEntry]) -> str:
    """Share names and encode one compact row per item for the wire."""
    names = dict.fromkeys(pair for entry in entries for pair in (
        (entry['owner'], entry['ownerName'], entry['ownerHtml']),
        (entry['sourceOwner'], entry['sourceName'], entry['sourceHtml'])))
    references = {pair: at for at,pair in enumerate(names)}
    # Older Review tabs read the Question type and ignore the Response flag.
    # Keep the answer flags at their wire positions for open tabs.
    rows = [[entry['key'], '' if entry['id']==entry['key'] else entry['id'],
             WIRE_TYPES.index(ReviewType.QUESTION if entry['type'] == ReviewType.RESPONSE else entry['type']),
             references[(entry['owner'],entry['ownerName'],entry['ownerHtml'])],
             references[(entry['sourceOwner'],entry['sourceName'],entry['sourceHtml'])],
             entry['title'], INDEX_STATES.index(entry['state']), entry['filed'], entry['updated'],
             entry['hiddenUntil'], '' if entry['urgency']=='normal' else entry['urgency'],
             *([entry.get('handoff'), entry.get('waitingWhy'), entry['type'] == ReviewType.RESPONSE,
                None, entry.get('unreadAnswer', False), True,
                *([True] if entry.get('answerFollowup') else [])] if entry.get('answering')
               else [entry.get('handoff'), entry.get('waitingWhy'), entry['type'] == ReviewType.RESPONSE,
                None, True] if entry.get('unreadAnswer')
               else [entry.get('handoff'), entry.get('waitingWhy'), True] if entry['type'] == ReviewType.RESPONSE
               else [entry.get('handoff'), entry['waitingWhy']] if 'waitingWhy' in entry
               else [entry['handoff']] if 'handoff' in entry else [])] for entry in entries]
    return json.dumps({'n':list(names),'r':rows},ensure_ascii=False,separators=(',',':')).replace(
        '&','\\u0026').replace('<','\\u003c').replace('>','\\u003e')


@dataclass(frozen=True)
class ReviewBodyInputs:
    """Keep the data required to render a card without reading its store."""
    browser: change_page.ReviewBrowser
    members: staff.StaffSnapshot
    words_rows: int
    assets: Mapping[str, str]
    zone: ZoneInfo
    names: staff_names.StaffNames
    view: ReviewBodyView = ReviewBodyView.TABLE
    linked_change: change_page.LinkedChange | None = None
    item_targets: item_links.TextLinks = item_links.NO_ITEM_TARGETS


@dataclass(frozen=True)
class ReviewIndexResponse:
    """Keep both encodings of a prepared index."""
    body: bytes = b''
    gzip_body: bytes = b''


@dataclass(frozen=True)
class SnapshotListHandoffs:
    """Keep the inputs for a refresh that reads only List changes."""
    keys: answer_sources.ReviewHandoffKeys
    rows: dict[str, answer_sources.ReviewHandoffRows]
    investigation_history: review_items.LinkedInvestigationHistory
    changes: item_changes.ShownChanges


class NoSnapshotListHandoffs(Enum):
    UNAVAILABLE = 'The snapshot has no complete List handoff read.'


@dataclass
class StudioReviewReads:
    """Keep the results of Studio lookups, including missing links."""

    publication: ref[ReviewCardRecords]
    links: dict[ListReviewKeys, dict[ListReviewKey, ReviewItem]] = field(default_factory=dict)
    targets: dict[tuple[str, str], tuple[item_links.ItemLinkTarget | str, ...]] = field(default_factory=dict)

    def current(self, records: Mapping[str, ReviewItem]) -> bool:
        if not isinstance(records, ReviewCardRecords):
            return False
        if self.publication() is records:
            return True
        return (all(published_list_reviews(records, request) == saved for request, saved in self.links.items())
                and all(records.inline_question_targets(*key) == saved for key, saved in self.targets.items()))


@dataclass(frozen=True, eq=False)
class ReviewCardRecords(Mapping[str, ReviewItem]):
    """Give the console the Review cards and a lookup for List detail."""
    cards: dict[str, ReviewItem]
    list_detail_records: Mapping[ListReviewKey, ReviewItem]
    item_targets: item_links.TextLinks
    studio_reads: StudioReviewReads | None = None

    @override
    def __getitem__(self, key: str) -> ReviewItem:
        return self.cards[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self.cards)

    @override
    def __len__(self) -> int:
        return len(self.cards)

    def copy(self) -> ReviewCardRecords:
        return ReviewCardRecords(self.cards.copy(), self.list_detail_records, self.item_targets)

    def inline_question_targets(self, key: str, studio_item: str) -> tuple[item_links.ItemLinkTarget | str, ...]:
        """Give the items and the tags that the Review question on this Studio item links."""
        targets = self._question_targets(key, studio_item)
        if self.studio_reads is not None:
            self.studio_reads.targets[key, studio_item] = targets
        return targets

    def _question_targets(self, key: str, studio_item: str) -> tuple[item_links.ItemLinkTarget | str, ...]:
        item = self.cards.get(key)
        if (item is None or not studio_question_at(item, studio_item)
                or not isinstance(item.source, review_items.QuestionSource)):
            return ()
        numbers: set[int] = set()
        tags: set[str] = set()

        def collect(markup: str) -> str:
            numbers.update(item_links.reference_numbers(markup))
            tags.update(item_links.reference_tags(markup))
            return markup

        _ = question_body(item.source.record.item, shown_filed_followups(item, studio_card=True), link=collect)
        return item_links.named_targets(self.item_targets, sorted(numbers), sorted(tags))


def published_list_reviews(records: Mapping[str, ReviewItem], request: ListReviewKeys
                           ) -> dict[ListReviewKey, ReviewItem]:
    """Select published copies for the requested List links."""
    selected: dict[ListReviewKey, ReviewItem] = {}
    for key in request.all:
        if isinstance(records, ReviewCardRecords) and key in request.open:
            item = records.list_detail_records.get(key)
            if item is not None:
                selected[key] = item
                continue
            if numbered_review_key(review_key(key)):
                continue
        item = records.get(review_key(key))
        if item is not None and (isinstance(key, str) or report_review_source(item) == key):
            selected[key] = item
    if isinstance(records, ReviewCardRecords) and records.studio_reads is not None:
        # The caller can add copies from disk to the result.
        records.studio_reads.links[request] = selected.copy()
    return selected


def pick_list_review(copies: Iterable[ReviewItem], members: staff.StaffSnapshot, *,
                     prefer_open: bool = True, retained: ReviewItem | None = None) -> ReviewItem | None:
    """Prefer an open copy. Keep a retained copy until refresh, or use the last copy in queue order."""
    latest = retained
    opened: list[ReviewItem] = []
    for item in copies:
        latest = item
        if prefer_open and numbered_review(item) and item.state is not ReviewState.DONE:
            opened.append(item)
    if retained is not None and (not opened or retained.state is not ReviewState.DONE):
        return retained
    if len(opened) < 2:
        return opened[0] if opened else latest

    checkout: tuple[Path, ...] = ()
    if opened[0].key.startswith('question/'):
        owner = opened[0].owner
        document = record_store.local_document(members.by_id(owner))
        current: tuple[Path, ...] = ()
        if document is not None:
            folder = update_registration.question_folder(document, update_registration.QuestionStaff.for_record(members))
            if isinstance(folder, update_registration.QuestionFolder):
                current = (folder.path,)
        checkout = record_store.known_folders(record_store.RecordKind.QUESTION, owner, current,
                                               document=document, history_scope=record_store.HistoryScope.CHECKOUT)

    archives = record_store.archive_folders(checkout)

    def order(item: ReviewItem) -> tuple[bool, datetime, str]:
        path = review_items.source_path(item)
        in_checkout = path.parent in checkout or any(path.is_relative_to(folder) for folder in archives)
        return in_checkout, review_items.order_date(item), str(path)

    return max(opened, key=order)


def resolve_list_reviews(records: Mapping[str, ReviewItem], request: ListReviewKeys,
                         *, read: Callable[[frozenset[str]], Iterable[ReviewItem]], members: staff.StaffSnapshot,
                         mode: ListReviewReadMode) -> Mapping[ListReviewKey, ReviewItem]:
    return resolve_list_review_rows(records, (request,), read=read, members=members, mode=mode)[0]


def resolve_list_review_rows(records: Mapping[str, ReviewItem], requests: Iterable[ListReviewKeys],
                             *, read: Callable[[frozenset[str]], Iterable[ReviewItem]], members: staff.StaffSnapshot,
                             mode: ListReviewReadMode) -> list[dict[ListReviewKey, ReviewItem]]:
    """Share the read for missing links and keep the published copies."""
    rows = [(request, published_list_reviews(records, request)) for request in requests]
    if mode is ListReviewReadMode.PUBLISHED_ONLY:
        return [published for _, published in rows]
    missing = [request.all - published.keys() for request, published in rows]
    wanted = frozenset(key for keys in missing for key in keys)
    if not wanted:
        return [published for _, published in rows]
    candidates: dict[str, list[ReviewItem]] = {}
    for item in read(frozenset(map(review_key, wanted))):
        candidates.setdefault(item.key, []).append(item)
    selected: dict[tuple[ListReviewKey, bool], ReviewItem | None] = {}
    for (request, published), keys in zip(rows, missing, strict=True):
        for key in keys:
            identity = key, key in request.open
            if identity not in selected:
                copies = candidates.get(review_key(key), ())
                eligible = copies if isinstance(key, str) else (item for item in copies if report_review_source(item) == key)
                selected[identity] = pick_list_review(eligible, members, prefer_open=identity[1])
            if (item := selected[identity]) is not None:
                published[key] = item
    return [published for _, published in rows]


@dataclass(frozen=True)
class ReviewSourceWatch:
    """Keep the stamp checks and the missing sources that share a missing ancestor."""
    paths: Mapping[Path, FileStamp]
    below_missing: Mapping[Path, list[Path]]

    @classmethod
    def from_stamps(cls, stamps: Mapping[Path, FileStamp]) -> ReviewSourceWatch:
        missing = sorted((path.parts, path) for path, stamp in stamps.items() if stamp == record_store.MISSING_STAMP)
        paths = dict(stamps)
        below_missing: dict[Path, list[Path]] = {}
        if missing:
            ancestor_parts, ancestor = missing[0]
            # Sorting path parts keeps every descendant after its ancestor.
            for parts, path in missing[1:]:
                if parts[:len(ancestor_parts)] == ancestor_parts:
                    below_missing.setdefault(ancestor, []).append(path)
                    del paths[path]
                else:
                    ancestor_parts, ancestor = parts, path
            for ancestor in below_missing:
                del paths[ancestor]
        return cls(paths, below_missing)

    def moved(self) -> dict[Path, FileStamp]:
        moved = {path: now for path, stamp in self.paths.items() if (now := source_stamp(path)) != stamp}
        for ancestor, descendants in self.below_missing.items():
            try:
                now = record_store.file_stamp(ancestor)
            except OSError:
                # A failed ancestor check cannot confirm that its descendants are missing.
                pass
            else:
                if now == record_store.MISSING_STAMP:
                    continue
                moved[ancestor] = now
            for path in descendants:
                if (now := source_stamp(path)) != record_store.MISSING_STAMP:
                    moved[path] = now
        return moved


@dataclass(frozen=True)
class ReviewSnapshot:
    """Own the current records, compact index and shell until the next complete update."""
    version: str
    records: dict[str, ReviewItem] | ReviewCardRecords
    entries: list[ReviewIndexEntry]
    members: staff.StaffSnapshot
    browser: change_page.ReviewBrowser
    words_rows: int
    refresh_seconds: float
    request_timeout_seconds: int
    card_motion: page_frame.CardMotion
    assets: dict[str,str]
    zone: ZoneInfo
    source_stamps: dict[Path, FileStamp]
    later: Mapping[str, int]
    names: staff_names.StaffNames
    log_max_height_rem: int
    page: bytes = b''
    page_gzip: bytes = b''
    full_index: ReviewIndexResponse = ReviewIndexResponse()
    read_at: float = 0
    sequence: int = 0
    render_seconds: float = 0
    notices: tuple[str, ...] = ()
    unavailable_cards: frozenset[str] = frozenset()
    title_limit: int = 100
    undo_enabled: bool = False
    delivery_window_seconds: int = record_table.DELIVERY_WINDOW_SECONDS
    submission_keys: dict[str, str] = field(default_factory=dict)
    partial: bool = False
    source_checks: record_store.SourceChecks = record_store.SourceChecks()
    list_handoffs: SnapshotListHandoffs | NoSnapshotListHandoffs = NoSnapshotListHandoffs.UNAVAILABLE
    numbered_reviews: tuple[ReviewItem, ...] = ()
    completed_copies: tuple[ReviewItem, ...] = ()
    list_detail_records: Mapping[ListReviewKey, ReviewItem] = field(default_factory=dict[ListReviewKey, ReviewItem])
    list_detail_sources: frozenset[Path] = frozenset()
    saved_list_records: Mapping[ListReviewKey, ReviewItem] = field(default_factory=dict[ListReviewKey, ReviewItem])
    item_targets: item_links.LinkTargets | card_links.CardLinks = item_links.NO_ITEM_TARGETS
    saved_links: Mapping[str, str] = field(default_factory=dict[str, str])
    list_view: record_store.ListView = field(default_factory=record_store.list_view)

    def stored_question(self, key: str) -> ReviewItem | None:
        """Read only the requested closed question. Prefer a current open copy."""
        if not key.startswith('question/'):
            return None
        item = pick_list_review((row for row in self.numbered_reviews if row.key == key), self.members)
        if item is None or item.state is not ReviewState.DONE:
            return None
        return review_items.read_cold_question(item, self.members, self.zone)

    def saved_item_url(self, key: str) -> str:
        if url := self.saved_links.get(key):
            return url
        if record := self.stored_question(key):
            origin = review_items.submission_origin(record)
            if isinstance(origin, new_item_dialog.ReviewSubmission):
                if url := self.saved_links.get('submission/question/' + origin.request_id):
                    return url
            return page_frame.STUDIO_PAGE_PATH + '#' + urlencode({'stored-question': key})
        return ''

    def __post_init__(self) -> None:
        # The console passes records to List detail. Keep its lookup on the same publication.
        records = self.records
        if isinstance(records, ReviewCardRecords):
            if records.list_detail_records is self.list_detail_records and records.item_targets is self.item_targets:
                return
            records = records.cards
        object.__setattr__(self, 'records', ReviewCardRecords(records, self.list_detail_records, self.item_targets))

    @cached_property
    def source_watch(self) -> ReviewSourceWatch:
        return ReviewSourceWatch.from_stamps(self.source_stamps)

    def facts(self) -> dict[str, float | str]:
        return {'readAt':self.read_at,'renderSeconds':self.render_seconds,'answeredAt':time.time(),
                'sequence':self.sequence,'generation':page_frame.snapshot_generation()}

    def index_response(self) -> bytes:
        return self.full_index.body

    def render(self, *, show: str = 'open') -> bytes:
        selected = next((value for value in SHOW_VALUES if value.lower() == show.lower()), 'open')
        if selected == 'open':
            return self.page
        return self.page.replace(b'data-show="open"', f'data-show="{selected}"'.encode(), 1).replace(
            record_table.chip_row('Show', SHOW_CHIPS, 'open').encode(),
            record_table.chip_row('Show', SHOW_CHIPS, selected).encode(), 1)

    def body(self, key: str, *, view: ReviewBodyView = ReviewBodyView.TABLE,
             studio_item: str = '',
             list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY,
             waiting_why: str | None = None) -> bytes:
        """Render one retained record without a store read. A linked card supplies its present waiting reason."""
        # Inline Studio Questions use the current Review card.
        item = self.records.get(key)
        if item is None:
            raise LookupError('This item is not in the current snapshot.')
        if not shows_on_review(item):
            raise OpenStudioReport(studio_report_url(item, targets=self.item_targets))
        if view is ReviewBodyView.STUDIO_INLINE:
            if not studio_question_open(item):
                raise LookupError('This question is no longer open.')
            if not studio_question_at(item, studio_item):
                raise LookupError('This question is no longer open on this item.')
            list_copy = list_review_copy(item)
        body = self.render_body(item, self.assets, view=view, list_copy=list_copy)
        if view is ReviewBodyView.STUDIO_INLINE:
            if body == CARD_ERROR:
                raise LookupError('The item is unavailable.')
            return body
        if view is ReviewBodyView.TABLE:
            if body == CARD_ERROR:
                return body
            return page_frame.complete_detail(self.with_summary(item, body))
        entry = next((entry for entry in self.entries if entry['key'] == key), None)
        if entry is None:
            entry = card_entry(item, self.members, self.names, self.zone)
        return render_card(self, entry, body.decode(), waiting_why=item.waiting_why if waiting_why is None else waiting_why)

    def with_summary(self, item: ReviewItem, body: bytes) -> bytes:
        summary = index_json([card_entry(item, self.members, self.names, self.zone)])
        return body + f'<script type="application/json" data-review-summary>{summary}</script>'.encode()

    def filed_item_url(self, root: Path, key: str, *, include_done: bool = False, allow_shown_id: bool = False) -> str:
        """Find the Studio location for a Review link."""
        item = self.records.get(key)
        if item is None:
            found = records_with_shown_id(self.records.values(), key) if allow_shown_id else []
            if not found and include_done:
                found = review_items.records_by_key(root, key, self.members, states=(ReviewState.DONE,))
                if allow_shown_id:
                    shown = review_items.completed_records_by_shown_id(root, key, self.members, TYPES)
                    found.extend(record for record in records_with_shown_id(shown, key) if record.key != key)
                if len(found) == 1:
                    found = review_items.apply_page_handoffs(found, self.zone, members=self.members)
            if len(found) == 1:
                item = found[0]
        if item is not None:
            if (allow_shown_id or not shows_on_review(item)) and (url := self.saved_links.get(item.key)):
                return url
            if not shows_on_review(item):
                return studio_report_url(item, targets=self.item_targets)
            if isinstance(handoff := item.exchange_handoff, review_items.FiledReviewExchange) and handoff.hides_card:
                return self.saved_links.get(item.key) or filed_item_target(handoff.destination, self.item_targets).studio_url()
            return self.withdrawn_change_url(item)
        return ""

    def withdrawn_change_url(self, item: ReviewItem) -> str:
        """Open the item in the Item column. A withdrawal takes the change off the reviews of that item."""
        if not isinstance(source := item.source, review_items.ChangeSource):
            return ""
        if source.row.get("Verdict") != change_page.change_review.WITHDRAWN or item.key in self.saved_links:
            return ""
        if not family_routes.is_moved(item.key):
            return ""
        number = source.row.get(change_page.change_review.ITEM, "").removeprefix("L")
        target = self.item_targets.target(int(number)) if number.isdecimal() else None
        return target.studio_url() if target is not None else ""

    def list_review_at(self, root: Path, address: str, key: str) -> ReviewItem:
        """Select the Review copy linked from this List item."""
        keeper, _, identity = address.partition('/')
        message = 'This item is not in the current snapshot.'
        if not keeper or not identity:
            raise LookupError(message)
        try:
            item = list_records.load(staff.StaffId(keeper), identity)
        except (FileNotFoundError, list_records.ListError) as error:
            raise LookupError(message) from error
        request = ListReviewKeys.for_items((item,))
        opened = frozenset(k for k in request.open if review_key(k) == key)
        closed = frozenset(k for k in request.closed if review_key(k) == key)
        if (key.startswith('question/') and item.state is not list_records.ItemState.CLOSED
                and any(exchange.source_key == key and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
                        and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN
                        for exchange in item.filed_exchanges)):
            opened = opened | {key}
        selected = self.list_reviews(root, ListReviewKeys(opened, closed))
        if selected:
            return next(iter(selected.values()))
        raise LookupError(message)

    def list_inline_body(self, root: Path, key: str, address: str) -> bytes:
        """Render the open Question that belongs to this List item."""
        try:
            item = self.refresh_list_copy(root, self.list_review_at(root, address, key))
        except LookupError as error:
            raise LookupError('This question is no longer open.') from error
        if not studio_question_open(item):
            raise LookupError('This question is no longer open.')
        if not studio_question_at(item, address):
            raise LookupError('This question is no longer open on this item.')
        assets: dict[str, str] = {}
        retain_asset(item, assets)
        copy = list_review_copy(item)
        body = self.render_body(item, assets, view=ReviewBodyView.STUDIO_INLINE,
                                list_copy=copy, list_action=copy, list_item=address)
        if body == CARD_ERROR:
            raise LookupError('The item is unavailable.')
        return body

    def list_reviews(self, root: Path, request: ListReviewKeys) -> Mapping[ListReviewKey, ReviewItem]:
        return resolve_list_reviews(
            self.records, request, members=self.members, mode=ListReviewReadMode.FILL_MISSING,
            read=lambda keys: read_requested_list_reviews(
                root, keys, self.members, self.zone, ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True),
                record_store.HistoryScope.ALL))

    def studio_list_review(self, root: Path, link: ListReviewLink, address: str) -> ReviewItem:
        """Check that Studio still selects the copy named by the form."""
        if address:
            selected = (self.list_review_at(root, address, link.key),)
        else:
            candidate = self.resolve_list_link(root, link)
            keys: set[ListReviewKey] = {link.key}
            if isinstance(scope := report_review_source(candidate), ListReportReview):
                keys.add(scope)
            selected = tuple(self.list_reviews(root, ListReviewKeys(frozenset(keys), frozenset())).values())
        for item in selected:
            if list_review_copy(item) == link.copy:
                return item
        raise LookupError(REVIEW_REVISION_CHANGED)

    def linked_card(self, root: Path, key: str, *, view: ReviewBodyView = ReviewBodyView.CARD,
                    legacy: str = '', allow_shown_id: bool = False,
                    selection: LinkedCardSelection = ListReviewCopySelection.BY_KEY,
                    list_item: str = '', surface: CardSurface = CardSurface.REVIEW) -> bytes:
        """Serve an active or completed card."""
        card = self.records.get(key)
        if card is None and allow_shown_id:
            found = records_with_shown_id(self.records.values(), key)
            if len(found) > 1:
                raise LookupError('This item is not in the current snapshot.')
            if found:
                card = found[0]
                key = card.key
        legacy_match = None
        if card is None and legacy and LEGACY_NUMBER.fullmatch(key):
            legacy_match = legacy_number_item(root, key, legacy, self)
            if legacy_match is None:
                raise LookupError('This item is not in the current snapshot.')
            key = legacy_match.key
            card = self.records.get(key)
        elif card is None and legacy:
            card = legacy_item(self.records.values(), key, legacy)
            if card is not None:
                key = card.key
        assets: dict[str, str] = {}
        list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY
        list_action = ''
        if isinstance(selection, (str, ReviewItem)):
            list_copy = selection if isinstance(selection, str) else list_review_copy(selection)
            link = ListReviewLink(key, list_copy)
            if view is ReviewBodyView.STUDIO_QUESTION and numbered_review_key(key):
                try:
                    item = self.studio_list_review(root, link, list_item)
                except LookupError:
                    return self.render_list_history(self.resolve_list_link(root, link), list_copy)
                list_action = list_copy
                item = self.refresh_list_copy(root, item)
            else:
                item = (self.resolve_list_link(root, link) if isinstance(selection, str)
                        else self.refresh_list_copy(root, selection))
                if card is None or list_review_copy(card) != list_copy:
                    return self.render_list_history(item, list_copy)
        elif card is None:
            if legacy_match is not None:
                item = review_items.apply_page_handoffs([legacy_match], self.zone, members=self.members)[0]
            else:
                item = completed_item(root, key, self.members, legacy=legacy, allow_shown_id=allow_shown_id,
                                      copies=self.completed_copies)
            if item is None:
                raise LookupError('This item is not in the current snapshot.')
            item = review_items.normalize_times(item, self.zone)
            retain_asset(item, assets)
        else:
            item = self.refresh_linked_review(root, card) if view is ReviewBodyView.STUDIO_QUESTION else card
        if shows_on_review(item):
            surface = CardSurface.REVIEW
        elif surface is CardSurface.REVIEW:
            if selection is ListReviewCopySelection.BY_KEY:
                report_view = (StudioReportView.LINKED_CARD if view is ReviewBodyView.STUDIO_QUESTION
                               else StudioReportView.PAGE)
                raise OpenStudioReport(studio_report_url(item, view=report_view, targets=self.item_targets))
            surface = CardSurface.STUDIO_LINKED
        if view is ReviewBodyView.STUDIO_QUESTION and list_copy is ListReviewCopySelection.BY_KEY:
            list_copy = list_review_copy(item)
        if item is card and not list_action and surface is CardSurface.REVIEW:
            return self.body(key, view=view, list_copy=list_copy, waiting_why=linked_card_reason(item, self.members))
        if card is not None or list_action:
            sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
            assets, _ = retain_record_assets(item, change_page.DeliveryStatus(root), sources)
        body = self.render_body(item, assets, view=view, list_copy=list_copy,
                                list_action=list_action, list_item=list_item)
        if view is ReviewBodyView.TABLE:
            return page_frame.complete_detail(body)
        entry = card_entry(item, self.members, self.names, self.zone)
        return render_card(self, entry, body.decode(), waiting_why=linked_card_reason(item, self.members), surface=surface)

    def studio_report(self, root: Path, key: str, *, view: StudioReportView = StudioReportView.PAGE) -> bytes:
        """Show the native report on Studio before a List item exists."""
        if view is StudioReportView.LINKED_CARD:
            return self.linked_card(root, key, view=ReviewBodyView.STUDIO_QUESTION, surface=CardSurface.STUDIO_LINKED)
        if url := self.saved_links.get(key):
            raise OpenStudioReport(url)
        item = self.records.get(key)
        assets = self.assets
        if item is None:
            item = completed_item(root, key, self.members, legacy='', copies=self.completed_copies)
            if item is None or shows_on_review(item):
                raise LookupError('The report is unavailable.')
            assets, _ = retain_record_assets(item, change_page.DeliveryStatus(root), ReviewSourceStamps())
        if shows_on_review(item):
            raise LookupError('The report is unavailable.')
        if isinstance(destination := studio_report_destination(item), ListDestination):
            raise OpenStudioReport(filed_item_target(destination, self.item_targets).studio_url())
        body = self.render_body(item, assets, view=ReviewBodyView.CARD)
        entry = card_entry(item, self.members, self.names, self.zone)
        return render_card(self, entry, body.decode(), waiting_why=item.waiting_why, surface=CardSurface.STUDIO_REPORT)

    def resolve_list_link(self, root: Path, link: ListReviewLink) -> ReviewItem:
        """Read the same source for the dialog and its attachments."""
        def matches(item: ReviewItem) -> bool:
            return item.key == link.key and list_review_copy(item) == link.copy

        card = self.records.get(link.key)
        if card is not None and matches(card):
            return self.refresh_list_copy(root, card)
        for item in self.list_detail_records.values():
            if matches(item):
                return self.refresh_list_copy(root, item)

        kind, _, value = link.key.partition('/')
        if kind in ('question', 'investigation'):
            copies = self.read_numbered_list_copy(link, kind, value)
        elif kind in ('proposal', 'efficiency'):
            copies = read_linked_project_records(root, (link.key,), self.members, self.zone,
                                                 ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True))
        else:
            copies = read_linked_change_candidates(root, frozenset((link.key,)), self.members, zone=self.zone)
        for item in copies:
            if matches(item):
                return self.refresh_list_copy(root, item)
        raise LookupError('This Review copy is no longer available.')

    def read_numbered_list_copy(self, link: ListReviewLink, kind: str, value: str) -> Iterable[ReviewItem]:
        """Find an unpublished copy in one owner's store."""
        owner, _, name = value.partition('/')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', owner) or not name or name != Path(name).name:
            return ()
        identity = staff.StaffId(owner)
        document = None
        current: tuple[Path, ...] = ()
        if kind == 'question':
            document = record_store.local_document(self.members.by_id(identity))
            if document is not None:
                folder = update_registration.question_folder(document, update_registration.QuestionStaff.for_record(self.members))
                if isinstance(folder, update_registration.QuestionFolder):
                    current = (folder.path,)
        folders = record_store.known_folders(record_store.RecordKind(kind), identity, current, document=document)
        for path in record_store.stored_paths(folders):
            if kind == 'question' and path.name != name:
                continue
            if list_review_copy_at(link.key, path) != link.copy:
                continue
            exact = review_items.ExactReviewRecord(path, link.key, identity)
            if kind == 'question':
                items = review_items.question_items(self.members, (), zone=self.zone, selection=exact)
            else:
                items = review_items.investigation_items(self.members, zone=self.zone, selection=exact)
            return review_items.apply_page_handoffs(
                [item for item in items if item.key == link.key], self.zone, members=self.members)
        return ()

    def refresh_list_copy(self, root: Path, item: ReviewItem) -> ReviewItem:
        """Keep a retained historical copy until the next publication."""
        card = self.records.get(item.key)
        scope = report_review_source(item)
        if (item is card or item is self.list_detail_records.get(item.key)
                or (isinstance(scope, ListReportReview) and item is self.list_detail_records.get(scope))):
            historical = card is None or list_review_copy(card) != list_review_copy(item)
            if historical and not review_items.source_path(item).exists():
                return item
            try:
                return self.refresh_linked_review(root, item)
            except LookupError:
                if not historical:
                    raise
                return item
        return review_items.normalize_times(item, self.zone)

    def refresh_linked_review(self, root: Path, item: ReviewItem) -> ReviewItem:
        """Read an edit to the same source before the next publication."""
        path = review_items.source_path(item)
        if self.source_stamps.get(path) == source_stamp(path):
            return item
        sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
        try:
            current = review_items.read_current(root, item, self.members, sources=sources)
        except (FileNotFoundError, review_items.ReviewRecordMissing) as error:
            raise LookupError('This item is no longer on the list.') from error
        return review_items.normalize_times(current, self.zone)

    def render_list_history(self, item: ReviewItem, list_copy: ListReviewCopy) -> bytes:
        """Show the linked copy with no actions on the current card."""
        assets: dict[str, str] = {}
        retain_asset(item, assets)
        body = self.render_body(item, assets, view=ReviewBodyView.LIST_HISTORY, list_copy=list_copy)
        entry = card_entry(item, self.members, self.names, self.zone)
        return render_card(self, entry, body.decode(), waiting_why=linked_card_reason(item, self.members))

    @property
    def body_sources(self) -> ReviewSourceStamps:
        return ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)

    def render_body(self, item: ReviewItem, assets: Mapping[str, str], *,
                    view: ReviewBodyView = ReviewBodyView.TABLE,
                    list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY,
                    list_action: str = '', list_item: str = '',
                    question_route: change_browser.QuestionRoute | change_browser.QuestionRouteReading =
                        change_browser.QuestionRouteReading.RESOLVE) -> bytes:
        if view in (ReviewBodyView.STUDIO_INLINE, ReviewBodyView.STUDIO_QUESTION) or not shows_on_review(item):
            stage = "Studio details"
        elif view is ReviewBodyView.LIST_HISTORY or item.state is ReviewState.DONE or item.key not in self.records:
            stage = "history details"
        else:
            stage = "details"
        body = CARD_ERROR
        if view is ReviewBodyView.LIST_HISTORY or item.key not in self.unavailable_cards:
            try:
                body = details(item, ReviewBodyInputs(self.browser, self.members, self.words_rows,
                    assets, self.zone, self.names, view, item_targets=self.item_targets),
                    question_route=question_route, list_copy=list_copy,
                    list_action=list_action, list_item=list_item).encode()
            except Exception as error:
                sources = self.body_sources
                if stage == "details":
                    sources.failure_reporter = partial(review_save_bug.file_source_failure, snapshot=True)
                sources.skipped(review_items.source_path(item), item.id, error, stage=stage)
            else:
                self.body_sources.loaded(review_items.source_path(item), item.id, stage=stage)
        return body


def list_destination(item: ReviewItem) -> ListDestination | investigation.NoListDestination:
    return item.moved_report


def refresh_card_owner(root: Path, snapshot: ReviewSnapshot, key: str) -> ReviewSnapshot:
    """Reload a test card and its owner when the user opens it."""
    from scripts.production.development_roles import is_test_kind

    item = snapshot.records.get(key)
    if item is None or not any(is_test_kind(row.kind) for row in snapshot.members.rows):
        return snapshot
    recipients = review_action_recipients(item, snapshot.members)
    identities = {item.owner, *(identity for route in recipients.values() for identity in route)}
    test_ids = {identity for identity in identities
                if (row := snapshot.members.by_id(identity)) is not None and is_test_kind(row.kind)}
    if not test_ids:
        return snapshot
    members = staff.authority_snapshot()
    try:
        current = review_items.read_current(root, item, members)
    except (FileNotFoundError, review_items.ReviewRecordMissing) as error:
        raise LookupError("This item is no longer on the list.") from error
    current = review_items.normalize_times(current, snapshot.zone)
    if current == item and all(page_frame.console_owner(members, identity) == page_frame.console_owner(snapshot.members, identity)
                               for identity in test_ids):
        return snapshot
    item = current
    records = {**snapshot.records, key: item}
    names = staff_names.StaffNames(members)
    assets = dict(snapshot.assets)
    retain_asset(item, assets)
    entry = card_entry(item, members, names, snapshot.zone)
    entries = [entry if saved["key"] == key else saved for saved in snapshot.entries]
    return replace(snapshot, records=records, entries=entries, members=members, names=names, assets=assets)


def report_url(destination: ListDestination) -> str:
    return page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(destination.keeper, destination.number)


def studio_report_url(item: ReviewItem, *, view: StudioReportView = StudioReportView.PAGE,
                      targets: item_links.TextLinks = item_links.NO_ITEM_TARGETS) -> str:
    if view is StudioReportView.LINKED_CARD:
        return page_frame.STUDIO_PAGE_PATH + '?' + urlencode({'report': item.key, 'view': view.value})
    destination = studio_report_destination(item)
    if isinstance(destination, ListDestination):
        return filed_item_target(destination, targets).studio_url()
    return page_frame.STUDIO_PAGE_PATH + '?' + urlencode({'report': item.key})


def studio_report_destination(item: ReviewItem) -> ListDestination | investigation.NoListDestination:
    destination = list_destination(item)
    if isinstance(destination, investigation.NoListDestination):
        handoff = item.exchange_handoff
        if isinstance(handoff, review_items.FiledReviewExchange) and handoff.hides_card:
            return handoff.destination
    return destination


def filed_item_target(destination: ListDestination,
                      targets: item_links.TextLinks) -> item_links.ItemLinkTarget:
    """Keep the filed keeper even when another List has the same number."""
    keeper, number = destination.keeper, destination.number
    shown = targets.target(number)
    closed = shown is None or shown.keeper != keeper or shown.closed
    return item_links.ItemLinkTarget(keeper, number, '', closed)


def list_report_evidence(report: list_records.ListReport, reviews: Mapping[str, ReviewItem],
                         failure: item_details.UnavailableScreenshot) -> str:
    """Render the answer and attachments from the selected Investigation."""
    if not report.evidence_key.startswith('investigation/'):
        return ''
    item = reviews.get(report.evidence_key)
    if item is None or not isinstance(item.source, review_items.InvestigationSource):
        return '<p>The original evidence is unavailable.</p>'
    original = item.source.record
    content = ''
    if original.answer:
        content += answer_section(original.answer)
    if isinstance(original.submission, new_item_dialog.ReviewSubmission):
        content += submission_assets(item.key, original.submission, list_copy=list_review_copy(item), failure=failure)
    return content


def retain_asset(item: ReviewItem, assets: dict[str, str]) -> None:
    _ = retain_asset_and_origin(item, assets)


def retain_asset_and_origin(item: ReviewItem, assets: dict[str, str], *,
                            image_root: Callable[[], Path] = change_routing.review_root) -> new_item_dialog.SubmissionOrigin:
    source = item.source
    if isinstance(source, review_items.ProposalSource):
        try:
            text = proposal_issue.read_issue(source.record.path)
        except proposal_issue.Refusal:
            try:
                _ = source.record.path.stat()
            except FileNotFoundError:
                raise review_items.ReviewRecordMissing('This item is no longer on the list.') from None
            raise
        assets[item.key] = change_page.review_text_html(FRONT_MATTER.sub('', text, count=1).strip(), inline=True)
    elif isinstance(source, review_items.ChangeSource) and source.row.get('Image'):
        assets['image:'+item.key] = change_review.image_path(source.row['Image'], root=image_root())
    origin = review_items.submission_origin(item)
    if isinstance(origin, new_item_dialog.ReviewSubmission):
        assets['submission:'+item.key] = submission_assets(item.key, origin)
    return origin


def retain_question_delivery(item: ReviewItem, assets: dict[str, str], status: change_page.DeliveryStatus,
                             sources: ReviewSourceStamps) -> None:
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        row = source.row['#']
        page = change_page.ReviewPage(source.path, source.path.parent, (row,), '')
        question = source.slots.question
    elif item.state == ReviewState.WAITING and isinstance(
            source, (review_items.QuestionSource, review_items.InvestigationSource,
                     review_items.ProposalSource, review_items.EfficiencySource)):
        page = review_actions.delivery_page(item, status)
        row = page.rows[0]
        path = status.path(page, row)
        sources.append(path)
        question = status.slots(page, row).question
    else:
        return
    if not isinstance(question, change_page.OpenQuestion) or isinstance(question, change_page.OpenFeedback):
        return
    sources.append(status.closeout_path(page, row))
    if change_page.review_question_failed(status, page, row, question):
        assets['question-delivery:'+item.key] = change_page.question_failure_html(True)


def _captured_memory_text(text: str | None, gib: float | None) -> str:
    if text is not None:
        return text
    return 'unavailable' if gib is None else f'{gib:g} GiB'


class ReviewCardAssets(NamedTuple):
    assets: dict[str, str]
    origin: new_item_dialog.SubmissionOrigin


def retain_record_assets(item: ReviewItem, status: change_page.DeliveryStatus,
                         sources: ReviewSourceStamps, *,
                         image_root: Callable[[], Path] = change_routing.review_root) -> ReviewCardAssets:
    """Keep the assets, submission origin and delivery notice for one card."""
    assets: dict[str, str] = {}
    origin = retain_asset_and_origin(item, assets, image_root=image_root)
    source = item.source
    if isinstance(source, review_items.ChangeSource) and (image := source.row.get('Image')):
        # An image record write replaces a file in the image's own folder.
        sources.append(image_root() / image_store.CHANGE_FOLDER / image)
    retain_question_delivery(item, assets, status, sources)
    return ReviewCardAssets(assets, origin)


SUBMISSION_EVIDENCE_STYLE = """
.review-attachments img{max-width:min(240px,100%);max-height:160px;object-fit:contain;margin-inline-end:8px}
.page-state-box[data-submission-page-state]{margin:12px 0 0;padding:12px 14px}
[data-submission-page-state] img{max-width:min(420px,100%);max-height:270px;object-fit:contain}
"""


def submission_assets(key: str, origin: new_item_dialog.ReviewSubmission, *, screenshot_url: str = "",
                      failure: item_details.UnavailableScreenshot = item_details.NO_SCREENSHOT_FAILURE,
                      list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY) -> str:
    """Render the saved evidence and references for one lazy card."""
    evidence = origin.evidence
    body = ''
    images = origin.images
    if isinstance(evidence, new_item_dialog.BuildStepEvidence):
        cells = ''.join('<div><dt>'+html.escape(cell.label)+'</dt><dd>'+html.escape(cell.value)+'</dd></div>'
                        for cell in evidence.cells)
        memory = evidence.memory
        segments = ' · '.join(f'{part.label} {_captured_memory_text(part.text, part.gib)}' for part in memory.segments)
        free = _captured_memory_text(memory.free_text, memory.free_for_next_gib)
        cap = _captured_memory_text(memory.cap_text, memory.queue_cap_gib)
        reading = html.escape(f'{free} free for the next step · Queue cap {cap}')
        tip = ''.join('<div><dd>'+html.escape(part.text)+'</dd></div>'
                      if isinstance(part, (new_item_dialog.TipDetail, new_item_dialog.TipCaption))
                      else '<div><dt>'+html.escape(part.label)+'</dt><dd>'+html.escape(part.value)+'</dd></div>'
                      for part in evidence.tip)
        body = ('<section data-submission-evidence><h3>Evidence</h3><strong>'+html.escape(evidence.title)
                +'</strong><p>'+html.escape(evidence.owner)+' · '+html.escape(evidence.captured_at)
                +'</p><dl>'+cells+'</dl><p>'+reading+'</p><p>'+html.escape(segments)
                +'</p><strong>'+html.escape(evidence.tip_title)+'</strong><p>'+html.escape(evidence.tip_status)
                +'</p><dl>'+tip+'</dl></section>')
    screenshot = review_submissions.PAGE_SCREENSHOT
    if isinstance(origin.page_state, new_item_dialog.BugPageState) and screenshot in images:
        page_data = origin.bug_page_data
        title = origin.page_state.title or (page_data.title if page_data else '') or 'the page'
        body += submission_screenshot(key, title, list_copy=list_copy)
        images = tuple(image for image in images if image != screenshot)
    reason = ""
    if screenshot not in origin.images and not screenshot_url:
        reason = failure.cause.sentence(failure.seconds)
    if images or reason or screenshot_url:
        links: list[str] = []
        if reason:
            links.append('<p class="description-empty">There is no screenshot of the page that you sent this from. '
                         + html.escape(reason) + '</p>')
        urls = [attachment_url(key, image, list_copy=list_copy) for image in images]
        if screenshot_url:
            urls.append(html.escape(screenshot_url, quote=True))
        for at, url in enumerate(urls, 1):
            links.append(f'<a href="{url}" target="_blank" rel="noopener"><img loading="lazy" '
                         + f'src="{url}" alt="Attachment {at}"></a>')
        body += '<section class="review-attachments"><h3>Attachments</h3>'+''.join(links)+'</section>'
    return body


def attachment_url(key: str, image: new_item_dialog.ImageReference, *,
                   list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY) -> str:
    values = {'key': key, 'id': image.id}
    if isinstance(list_copy, str):
        values['list-copy'] = list_copy
    path = ATTACHMENT_PATH if isinstance(list_copy, str) else SAVED_ATTACHMENT_PATH
    return html.escape(path+'?'+urlencode(values), quote=True)


def submission_screenshot(key: str, title: str, *,
                          list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY) -> str:
    url = attachment_url(key, review_submissions.PAGE_SCREENSHOT, list_copy=list_copy)
    caption = html.escape('Screenshot of '+title, quote=True)
    return ('<section class="page-state-box" data-submission-page-state>'
            f'<figure><a data-image-zoom href="{url}" target="_blank" rel="noopener">'
            f'<img src="{url}" loading="lazy" alt="{caption}"></a><figcaption>{caption}</figcaption></figure></section>')


def has_open_review_question(item: ReviewItem) -> bool:
    """Find Nate's open question in a Review record."""
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        return (item.state != ReviewState.DONE
                and isinstance(source.slots.question, delivery_state.OpenQuestion)
                and not isinstance(source.slots.question, review_items.OpenFeedback))
    if item.state != ReviewState.WAITING:
        return False
    if isinstance(source, review_items.QuestionSource):
        fields = source.record.item
        origin = review_items.submission_origin(item)
        return 'followup' in fields and (
            not isinstance(origin, new_item_dialog.ReviewSubmission)
            or origin.reply_wait_revision != reply_proofs.INITIAL_REPLY_WAIT
            or bool(fields.get('followups')))
    return any(event.who == 'nate' and event.words.startswith('question: ') for event in item.log)


def card_entry(item: ReviewItem, members: staff.StaffSnapshot, names: staff_names.StaffNames,
               zone: ZoneInfo) -> ReviewIndexEntry:
    owner = owner_name(item, members)
    source = review_items.name(item.source_unit, members)
    filed = item.times.filed
    entry = ReviewIndexEntry(key=item.key, id=item.id, type=item.type, owner=str(item.owner),
        sourceOwner=str(item.source_unit), ownerName=owner, title=item.title, state=item.state,
        filed=int(filed.timestamp()) if isinstance(filed, datetime) else 0, updated=item.times.revision,
        hiddenUntil=item.times.later.timestamp()*1000 if isinstance(item.times.later, datetime) else 0,
        sourceName=source, urgency=item.urgency.level, ownerHtml=names.html(item.owner, owner),
        sourceHtml=names.html(item.source_unit, source))
    unread_answer = item.unread_answer
    if unread_answer:
        entry['unreadAnswer'] = True
    open_followup = has_open_review_question(item)
    reply = the_list.reply_chip(open_question=open_followup, open_followup=open_followup, unread_answer=unread_answer)
    if reply is the_list.ListChip.ANSWERING:
        entry['answering'] = True
        source = item.source
        if isinstance(source, review_items.QuestionSource):
            fields = source.record.item
            if 'review_submission' in fields and fields.get('followups'):
                entry['answerFollowup'] = True
    if isinstance(item.source, review_items.ChangeSource) and item.source.handed_at is not None:
        requested = item.source.handed_at.astimezone(zone)
        entry['handoff'] = (requested.isoformat(), requested.strftime('%b %d %H:%M %Z'))
    # The row has no space for a picture. The opened card shows it.
    if (item.state == ReviewState.WAITING and (waiting_why := pasted_image.without_images(item.waiting_why)) and (
            isinstance(item.source, review_items.ChangeSource)
            or isinstance(review_items.submission_origin(item), new_item_dialog.ReviewSubmission))):
        entry['waitingWhy'] = waiting_why
    validate_text(entry['title'])
    for value in entry.values():
        if isinstance(value, str):
            _ = value.encode('utf-8')
    return entry


def validate_body_inputs(item: ReviewItem, assets: Mapping[str, str]) -> None:
    for event in chain(item.log, item.undated_log):
        validate_text(event.who)
        validate_text(event.words)
    for text in assets.values():
        validate_text(text)


def validate_text(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError('A card field must be text.')
    _ = value.encode('utf-8')


def pack_snapshot(snapshot: ReviewSnapshot, index: str, started: float) -> ReviewSnapshot:
    snapshot = replace(snapshot, render_seconds=time.perf_counter()-started,
                       sequence=page_frame.next_snapshot_sequence())
    metadata = (',"version":'+json.dumps(snapshot.version)
               +',"notices":'+json.dumps(snapshot.notices)
               +',"presentation":'+json.dumps({'zone':snapshot.zone.key,'later':dict(snapshot.later),
                                                'titleLimit':snapshot.title_limit,
                                                'logMaxHeightRem':snapshot.log_max_height_rem,
                                                'requestTimeoutSeconds':snapshot.request_timeout_seconds,
                                                'deliveryWindowSeconds':snapshot.delivery_window_seconds,
                                                'cardFadeOutMs':snapshot.card_motion.fade_out_ms,
                                                'cardFadeInMs':snapshot.card_motion.fade_in_ms})
               +',"facts":'+json.dumps(snapshot.facts())+'}').encode()
    body = b'{"index":'+index.encode()+metadata
    full_index = ReviewIndexResponse(body, gzip.compress(body, compresslevel=1, mtime=0))
    page = render_shell(snapshot,index,started,snapshot.read_at)
    return replace(snapshot, page=page, page_gzip=gzip.compress(page, compresslevel=1, mtime=0),
                   full_index=full_index)


def pack_complete_snapshot(snapshot: ReviewSnapshot, started: float) -> ReviewSnapshot:
    """Name the complete snapshot by what its readers see."""
    index = index_json(snapshot.entries)
    records = snapshot.records
    cards = records.cards if isinstance(records, ReviewCardRecords) else records
    retained = repr((cards, snapshot.assets, snapshot.members.rows, snapshot.browser,
                     snapshot.words_rows, snapshot.refresh_seconds, snapshot.request_timeout_seconds,
                     snapshot.card_motion, snapshot.zone.key, snapshot.notices,
                     sorted(snapshot.unavailable_cards), snapshot.later, snapshot.title_limit,
                     snapshot.delivery_window_seconds, snapshot.names.colors, snapshot.log_max_height_rem,
                     snapshot.undo_enabled, snapshot.item_targets.items, sorted(snapshot.item_targets.tags)))
    version = hashlib.sha256((index+retained).encode()).hexdigest()[:20]
    return pack_snapshot(replace(snapshot, version=version), index, started)


def track_list_folders(sources: ReviewSourceStamps) -> None:
    """Watch for handoffs in existing owners' List folders."""
    root = record_store.list_root()
    for name, _ in sorted(sources.entries.get(root, ())):
        owner = root / name
        if owner.is_dir() and not owner.is_symlink():
            folder = list_records.folder(staff.StaffId(name))
            if name != 'counts' or folder.exists():
                sources.append(folder)


@dataclass(frozen=True)
class ListReviewPublicationInputs:
    """Keep the requested List links and the sources that supplied them."""

    request: ListReviewKeys
    sources: ReviewSourceStamps
    rows: list[the_list.ListReviewRow]
    aliases: dict[Path, list[staff.StaffId]]

    @classmethod
    def read(cls) -> ListReviewPublicationInputs:
        sources = ReviewSourceStamps()
        aliases: dict[Path, list[staff.StaffId]] = {}
        rows = the_list.display_list_review_rows(sources=sources, aliases=aliases,
                                                 on_read_error=lambda path, error: sources.skipped(path, '', error))
        request = ListReviewKeys.for_list_links((row.item, row.original_question) for row in rows
                                                if row.item.state is not list_records.ItemState.CLOSED)
        return cls(request, sources, rows, aliases)

    @property
    def investigation_history(self) -> review_items.LinkedInvestigationHistory:
        return review_items.LinkedInvestigationHistory(frozenset(
            key for identity in self.request.open if (key := review_key(identity)).startswith('investigation/')))


class SnapshotReviewRecords(NamedTuple):
    cards: list[ReviewItem]
    numbered_reviews: tuple[ReviewItem, ...]
    list_publication: ListReviewPublicationInputs


def numbered_review_key(key: str) -> bool:
    return key.startswith(('question/', 'investigation/'))


def numbered_review(item: ReviewItem) -> bool:
    return item.type in (*review_items.QUESTION_TYPES, *review_items.INVESTIGATION_TYPES)


class ListViewChanged(Exception):
    """The stable read must start again with the current List view."""


def end_build_step(name: str) -> None:
    record_build_step(name)
    if record_store.list_view() != record_store.current_list_view():
        raise ListViewChanged()


def snapshot_review_records(root: Path, members: staff.StaffSnapshot, zone: ZoneInfo,
                            sources: ReviewSourceStamps, *, questions: list[ReviewItem],
                            efficiency_ledgers: tuple[tuple[Path, staff.StaffId], ...]) -> SnapshotReviewRecords:
    """Use the prepared Questions for Review cards and List detail."""
    documents = review_items.local_review_documents(members)
    end_build_step("documents")
    active = review_items.selected_states('active')
    changes = review_items.change_items(root, members, zone=zone, states=active, sources=sources)
    end_build_step("changes")
    list_publication = ListReviewPublicationInputs.read()
    end_build_step("List publication")
    reports = review_items.investigation_items(members, zone=zone, sources=sources,
                                               history=list_publication.investigation_history)
    end_build_step("investigations")
    proposals = review_items.proposal_items(members, documents, zone=zone, states=active, sources=sources,
                                            include_registered=True)
    end_build_step("proposals")
    efficiencies = review_items.efficiency_items(members, documents, zone=zone, states=active, sources=sources,
                                                 prepared_ledgers=efficiency_ledgers)
    end_build_step("efficiencies")
    items = review_items.with_later([*questions, *changes, *reports, *proposals, *efficiencies], sources, zone=zone)
    cards = current_cards(items, reports, sources, zone)
    numbered = review_items.ordered([item for item in items if numbered_review(item)],
                                    sources, zone)
    end_build_step("order")
    return SnapshotReviewRecords(cards, tuple(numbered), list_publication)


def current_cards(items: list[ReviewItem], reports: list[ReviewItem],
                  sources: ReviewSourceStamps, zone: ZoneInfo) -> list[ReviewItem]:
    """Keep active cards and the completed records that still have a List handoff."""
    active = review_items.selected_states('active')
    cards = review_items.ordered([item for item in items if item.state in active or review_items.question_moved(item)], sources, zone)
    # A bad Later value can exclude a completed report from items. Its List destination still applies.
    for item in reports:
        if (item.state == ReviewState.DONE
                and isinstance(source := item.source, review_items.InvestigationSource)
                and (isinstance(source.record.list_destination, ListDestination)
                     or isinstance(source.record.list_move, investigation.PendingListMove))):
            cards.append(item)
    open_keys = {item.key for item in cards if numbered_review(item) and item.state is not ReviewState.DONE}
    return [item for item in cards if item.state is not ReviewState.DONE or item.key not in open_keys]


def linked_review_keys(item: list_records.ListItem) -> tuple[str, ...]:
    """Name the linked Review records that the List item displays."""
    if item.question_kind is not list_records.NoQuestionItem.ORDINARY:
        return ()
    keys = item.reviews
    if item.record_details:
        moved = set(investigation.moved_keys(item))
        keys = tuple(key for key in keys if key not in moved)
    origin = item.native_question
    if isinstance(origin, list_records.NativeQuestionItem) and origin.kind is list_records.QuestionItemKind.TO_NATE:
        return tuple(key for key in keys if key != origin.source_key)
    return keys


def review_detail_keys(item: list_records.ListItem, *, change_keys: frozenset[str] = NO_LINKED_CHANGE_KEYS,
                       original_question: str | None = None) -> tuple[str, ...]:
    keys = tuple(key for key in linked_review_keys(item) if key not in change_keys)
    native = item.native_question
    if isinstance(native, list_records.NativeQuestionItem):
        question_key = (native.source_key if native.kind is list_records.QuestionItemKind.TO_NATE
                        else the_list.original_question_link(item) if original_question is None else original_question)
        if question_key and question_key not in change_keys and question_key not in keys:
            keys = (*keys, question_key)
    for report in list_records.item_reports(item):
        if item.record_details and any(key in (report.evidence_key, report.original_evidence_key)
                                       for key in investigation.moved_keys(item)):
            continue
        if report.evidence_key not in change_keys and report.evidence_key not in keys:
            keys = (*keys, report.evidence_key)
    return keys


class EfficiencyHolderSearch(Enum):
    SEARCH_LIST = "Search the List for efficiency holders."


type EfficiencyHolders = Sequence[the_list.ListReviewRow] | EfficiencyHolderSearch


def read_linked_efficiencies(keys: Iterable[str], members: staff.StaffSnapshot,
                             zone: ZoneInfo, sources: ReviewSourceStamps, *,
                             rows: EfficiencyHolders = EfficiencyHolderSearch.SEARCH_LIST) -> list[ReviewItem]:
    """Use display rows to select IDs. Read the paths and Review items from disk."""
    wanted = dict.fromkeys(key for key in keys if key.startswith(candidates.KEY_START))
    if not wanted:
        return []
    documents = review_items.local_review_documents(members)
    only_items = (list_records.AllItems.INCLUDED if isinstance(rows, EfficiencyHolderSearch) else
                  frozenset(row.item.id for row in rows for report in list_records.item_reports(row.item)
                            if report.kind is list_records.ReportKind.EFFICIENCY and report.evidence_key in wanted))
    saved_candidates = tuple(candidates.list_candidates(only_items))
    paths: dict[str, Path] = {}
    for saved in saved_candidates:
        if saved.key in wanted:
            sources.append(saved.path)
            paths[saved.key] = saved.path
    grouped: dict[Path, set[str]] = {}
    for key in wanted:
        ledger, _, position = key.removeprefix(candidates.KEY_START).rpartition("/")
        path = paths.get(key) or (Path(ledger) if position.isdecimal() else Path())
        if path.is_absolute():
            grouped.setdefault(path, set()).add(key)
    if not grouped:
        return []
    selection = review_items.ReviewRecordPaths({path: frozenset(group) for path, group in grouped.items()})
    return review_items.efficiency_items(members, documents, zone=zone, sources=sources, selection=selection,
                                         saved_candidates=saved_candidates)


def read_linked_project_records(root: Path, keys: Sequence[str], members: staff.StaffSnapshot,
                                zone: ZoneInfo, sources: ReviewSourceStamps, *,
                                rows: EfficiencyHolders = EfficiencyHolderSearch.SEARCH_LIST) -> list[ReviewItem]:
    """The sorted keys put efficiencies before proposals."""
    efficiencies = read_linked_efficiencies(keys, members, zone, sources, rows=rows)
    items = review_items.ordered(review_items.with_later(efficiencies, sources, zone=zone), sources, zone)
    items.sort(key=lambda item: item.key)
    for key in keys:
        kind, _, value = key.partition('/')
        if kind == 'proposal' and (path := Path(value)).is_absolute():
            items.extend(review_items.project(root, members, (ReviewType.PROPOSAL,), review_items.REVIEW_STATES,
                                              None, sources, review_items.ReviewRecordPaths({path: frozenset({key})}), zone))
    return items


def read_requested_list_reviews(root: Path, keys: frozenset[str], members: staff.StaffSnapshot,
                                zone: ZoneInfo, sources: ReviewSourceStamps,
                                history_scope: record_store.HistoryScope, *,
                                opened: Sequence[list_records.ScannedListRow] = ()) -> list[ReviewItem]:
    """Read the Review stores that can supply the requested List links."""
    questions: dict[staff.StaffId, set[str]] = {}
    reports: dict[staff.StaffId, set[str]] = {}
    proposals: dict[Path, set[str]] = {}
    for key in keys:
        kind, _, value = key.partition('/')
        if kind == 'question':
            owner, _, name = value.partition('/')
            if name:
                questions.setdefault(staff.StaffId(owner), set()).add(name)
        elif kind == 'investigation':
            owner, _, identity = value.partition('/')
            if owner and identity:
                reports.setdefault(staff.StaffId(owner), set()).add(identity)
        elif kind == 'proposal':
            path = Path(value.removeprefix(proposals_table.BACKLOG_KEY).split(': ', 1)[0]
                        if value.startswith(proposals_table.BACKLOG_KEY) else value)
            if path.is_absolute():
                proposals.setdefault(path, set()).add(key)

    items: list[ReviewItem] = []
    items.extend(read_linked_change_candidates(root, keys, members, zone=zone, sources=sources))
    if questions:
        items.extend(review_items.question_items(members, (), zone=zone, sources=sources,
                                                 selected_questions=questions, history_scope=history_scope))
    if reports:
        items.extend(review_items.investigation_items(members, owners=tuple(sorted(reports)), zone=zone, sources=sources,
                                                      linked_ids=reports))
    if proposals:
        documents = review_items.local_review_documents(members)
        selection = review_items.ReviewRecordPaths({path: frozenset(wanted) for path, wanted in proposals.items()})
        items.extend(review_items.proposal_items(members, documents, sources=sources, include_registered=True,
                                                 zone=zone, selection=selection))
    items.extend(read_linked_efficiencies(keys, members, zone, sources))
    ordered = review_items.ordered(review_items.with_later(items, sources, zone=zone), sources, zone)
    return review_items.apply_page_handoffs([item for item in ordered if item.key in keys], zone,
                                            sources=sources, members=members, opened=opened)


def saved_item_links(rows: list[the_list.ListReviewRow], numbered: tuple[ReviewItem, ...]) -> dict[str, str]:
    aliases: list[tuple[str, str]] = []
    destinations: list[tuple[str, ListDestination]] = []
    for review in numbered:
        if isinstance(review.source, review_items.InvestigationSource):
            record = review.source.record
            if isinstance(record.list_destination, ListDestination):
                destinations.append((review.key, record.list_destination))
            if record.submission_scope:
                aliases.append((record.submission_scope, review.key))
        elif isinstance(origin := review_items.submission_origin(review), new_item_dialog.ReviewSubmission):
            source = 'submission/question/' + origin.request_id
            aliases.append((source, review.key))
            identity = review.id.rpartition('/')[2]
            aliases.append((new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION,
                                                           review.owner, identity, origin.request_id), source))
    targets = item_links.old_item_targets(rows, aliases, destinations)
    urls: dict[int, str] = {}
    for row in targets.values():
        if id(row) not in urls:
            urls[id(row)] = item_links.ItemLinkTarget(
                row.keeper, row.item.number, '', row.item.state is list_records.ItemState.CLOSED).studio_url()
    return {key: urls[id(row)] for key, row in targets.items()}


@dataclass(frozen=True)
class PublishedListRecords:
    saved_links: Mapping[str, str]
    details: dict[ListReviewKey, ReviewItem]
    sources: frozenset[Path]
    item_targets: item_links.LinkTargets


def project_list_details(links: Mapping[ListReviewKey, ReviewItem], records: Mapping[str, ReviewItem],
                         members: staff.StaffSnapshot, zone: ZoneInfo, inputs: ReviewSourceStamps,
                         handoff_index: the_list.ReviewHandoffIndex) -> dict[ListReviewKey, ReviewItem]:
    """Keep the state and waiting reason of the selected copy. Share only the handoff fields with its card."""
    published: dict[ListReviewKey, ReviewItem] = {}
    pending: dict[ListReviewKey, ReviewItem] = {}
    for key, item in links.items():
        card = records.get(review_key(key))
        if card is not None and card.source is item.source:
            projected = replace(item, exchange_handoff=card.exchange_handoff, moved_report=card.moved_report)
            published[key] = card if projected == card else projected
        else:
            pending[key] = review_items.read_cold_question(item, members, zone)
    items = answer_sources.apply_review_handoffs(
        list(pending.values()), zone, sources=inputs, members=members, index=handoff_index)
    published.update(zip(pending, items, strict=True))
    return published


def publish_list_records(root: Path, records: Mapping[str, ReviewItem], members: staff.StaffSnapshot,
                         zone: ZoneInfo, sources: ReviewSourceStamps, numbered_reviews: tuple[ReviewItem, ...],
                         publication: ListReviewPublicationInputs,
                         handoff_index: the_list.ReviewHandoffIndex) -> PublishedListRecords:
    """Publish the Review records that open List items use."""
    inputs = publication.sources
    request = publication.request
    numbered_keys = {key for identity in request.open
                     if (key := review_key(identity)).startswith(('question/', 'investigation/'))}
    request = replace(request, open=frozenset(request.open - (records.keys() - numbered_keys)))

    def read(missing: frozenset[str]) -> Iterator[ReviewItem]:
        yield from (item for item in numbered_reviews if item.key in missing)
        wanted = missing - numbered_keys
        if not wanted:
            return
        selected = list(read_linked_change_candidates(root, wanted, members, zone=zone, sources=inputs))
        remaining = sorted(wanted - {item.key for item in selected})
        selected.extend(read_linked_project_records(root, remaining, members, zone, inputs, rows=publication.rows))
        items = [item for item in selected if item.key in wanted]
        yield from review_items.ordered(review_items.with_later(items, inputs, zone=zone), inputs, zone)

    links = resolve_list_reviews({}, request, read=read, members=members, mode=ListReviewReadMode.FILL_MISSING)
    published = project_list_details(links, records, members, zone, inputs, handoff_index)
    root_path = record_store.list_root()
    _ = inputs.before_read.pop(root_path, None)
    _ = inputs.entries.pop(root_path, None)
    for path, stamp in inputs.before_read.items():
        _ = sources.before_read.setdefault(path, stamp)
    for path, entries in inputs.entries.items():
        _ = sources.entries.setdefault(path, entries)
    sources.notices.update(inputs.notices)
    return PublishedListRecords(saved_item_links(publication.rows, numbered_reviews), published,
                                frozenset(inputs.before_read.keys() - inputs.entries.keys()),
                                item_links.LinkTargets(
                                    item_links.item_link_targets(map(item_links.row_target, publication.rows), members,
                                                                 folder_aliases=publication.aliases),
                                    frozenset(tag.text for row in publication.rows for tag in row.item.tags)))


def saved_list_reviews(root: Path, snapshot: ReviewSnapshot, previous: Mapping[ListReviewKey, ReviewItem],
                       keys: set[str], saved: ReviewItem | ReviewRecordNotPublished, members: staff.StaffSnapshot,
                       zone: ZoneInfo, sources: ReviewSourceStamps
                       ) -> tuple[dict[ListReviewKey, ReviewItem], ReviewItem | ReviewRecordNotPublished]:
    """Keep List links across edits and find an open copy when one closes."""
    retained = {key: item for key, item in previous.items() if review_key(key) not in keys}
    if not isinstance(saved, ReviewItem) or not numbered_review(saved):
        return retained, saved
    scope = report_review_source(saved)
    links = frozenset(key for key in previous if review_key(key) == saved.key and (isinstance(key, str) or key == scope))
    retained.update({key: item for key, item in previous.items() if review_key(key) == saved.key and key not in links})
    saved = review_items.normalize_times(saved, zone)
    if saved.state is not ReviewState.DONE:
        copy = list_review_copy(saved)
        for key in links:
            prior = previous[key]
            preferred = saved if list_review_copy(prior) == copy else prior
            picked = pick_list_review((saved,), members, retained=preferred)
            assert picked is not None
            retained[key] = picked
        return retained, saved

    # Only a known copy can replace the saved copy before the next complete publication.
    copies: list[ReviewItem] = []
    saved_path = review_items.source_path(saved)
    published = snapshot.records.get(saved.key)
    records = chain(previous.values(), snapshot.numbered_reviews, (published,) if published is not None else ())
    paths: set[Path] = {saved_path}
    for candidate in records:
        if candidate.key != saved.key:
            continue
        path = review_items.source_path(candidate)
        if path in paths:
            continue
        paths.add(path)
        with guard_source(path, sources, skip=(FileNotFoundError, review_items.ReviewRecordMissing), reports_load=True):
            fresh = review_items.read_current(root, candidate, members, sources=sources)
            if fresh.state is not ReviewState.DONE:
                copies.append(fresh)
    for key in links:
        eligible = copies if isinstance(key, str) else (item for item in copies if report_review_source(item) == key)
        picked = pick_list_review(eligible, members, retained=saved)
        assert picked is not None
        retained[key] = picked
    return retained, pick_list_review(copies, members, retained=saved) or saved


@dataclass(frozen=True)
class PreparedReviewQuestions:
    """Keep the Questions and the source indexes prepared before assembly."""

    questions: list[ReviewItem]
    sources: ReviewSourceStamps
    zone: ZoneInfo
    actions: for_you.ForYouSnapshot
    change_ranges: change_review.PreparedReviewedRanges
    efficiency_ledgers: tuple[tuple[Path, staff.StaffId], ...]
    efficiency_indexes: dict[Path, review_items.PreparedEfficiencyLedger]
    started: float
    read_at: float


def prepare_review_questions(root: Path, *,
                             question_queue: review_items.QuestionQueueCache | review_items.QuestionQueueRead
                             = review_items.QuestionQueueRead.FROM_DISK) -> PreparedReviewQuestions:
    """Read the Question history and prepare indexes before assembly."""
    started, read_at = time.perf_counter(), time.time()
    folder = root / change_page.CONSOLE_FOLDER
    sources = ReviewSourceStamps(partial(review_save_bug.file_source_failure, snapshot=True), recover_failures=True)
    if record_store.page_view_installed():
        sources.append(state_root() / admission.STATE_FILE)
    sources.extend((folder/change_browser.MANIFEST, staff.record_path(), record_store.list_root(),
                    change_review.lists_directory(), urgency.state_dir(), conf.path('review_links'), conf.path('production'), conf.path('statusline'),
                    conf.path('user_zone'), conf.path('change_review'), conf.path('console'), conf.path('machines'),
                    conf.path(producer_map.STEM), record_store.view_store_path(reply_proofs.folder()), root / settings_page.SETTINGS_FILE))
    zone = user_zone()
    sources.extend(for_you.source_paths())
    actions = for_you.read(include_card_details=False, skipped_action=lambda path, error: sources.skipped(path, '', error),
                          question_headers_only=True)
    if sources.pending_loads and not any(entry.source == "actions" for entry in actions.unavailable):
        folder = ActionStore().folder
        for label in tuple(sources.pending_loads):
            path = Path(label)
            if path.parent == folder and path.suffix == ".json" and (path, "") not in sources.notices:
                sources.loaded(path)
    end_build_step("actions")
    documents = review_items.local_review_documents(actions.members)
    questions = (question_queue.read(actions.members, documents, zone, sources)
                 if isinstance(question_queue, review_items.QuestionQueueCache)
                 else review_items.question_items(actions.members, documents, zone=zone, sources=sources))
    end_build_step("questions")
    change_folder = change_review.lists_directory()
    ranges = change_review.prepare_reviewed_ranges(
        source_paths(change_folder, change_review.PREFIX+'*.md', sources=sources))
    ledgers = () if candidates.moved() else tuple(review_items.production_efficiency_ledgers(actions.members, documents, sources))
    indexes: dict[Path, review_items.PreparedEfficiencyLedger] = {}
    for path, _ in ledgers:
        sources.append(path)
        stamp = record_store.MISSING_STAMP
        try:
            stamp = record_store.file_stamp(path)
            if stamp != record_store.MISSING_STAMP:
                indexes[path] = review_items.PreparedEfficiencyLedger(stamp, efficiency_reviews.efficiency_ledger_index(path, stamp))
        except record_store.ReviewSourceRevisionChanged:
            raise
        except (OSError, UnicodeError) as error:
            if isinstance(error, FileNotFoundError) and stamp != record_store.MISSING_STAMP:
                raise record_store.ReviewSourceRevisionChanged(str(path)) from error
            indexes[path] = review_items.PreparedEfficiencyLedger(stamp, error)
    end_build_step("ranges and ledgers")
    return PreparedReviewQuestions(questions, sources, zone, actions, ranges,
                                   tuple((path, owner) for path, owner in ledgers if path in indexes),
                                   indexes, started, read_at)


@record_store.shared_record_folders()
def build_snapshot(root: Path, *, prepared: PreparedReviewQuestions | review_items.QuestionQueueRead
                   = review_items.QuestionQueueRead.FROM_DISK) -> ReviewSnapshot:
    """Read the remaining stores and retain all request dependencies."""
    try:
        first = prepare_review_questions(root) if isinstance(prepared, review_items.QuestionQueueRead) else prepared
        with new_item_dialog.saved_submission_settings(conf.read('review_links')):
            return assemble_snapshot(root, first)
    except record_store.ReviewSourceRevisionChanged:
        fresh = prepare_review_questions(root)
        with new_item_dialog.saved_submission_settings(conf.read('review_links')):
            return assemble_snapshot(root, fresh)


def card_snapshot(root: Path, members: staff.StaffSnapshot, zone: ZoneInfo, items: list[ReviewItem],
                  sources: ReviewSourceStamps) -> ReviewSnapshot:
    """Prepare the same card data and settings for a single request and a complete publication."""
    folder = root / change_page.CONSOLE_FOLDER
    token, initial = change_browser.browser_manifest(folder)
    names = staff_names.StaffNames(members)
    records: dict[str, ReviewItem] = {}
    entries: list[ReviewIndexEntry] = []
    assets: dict[str, str] = {}
    submission_keys: dict[str, str] = {}
    unavailable_cards: set[str] = set()
    status = change_page.DeliveryStatus(root)
    image_root = cache(change_routing.review_root)
    for item in items:
        path = review_items.source_path(item)
        with guard_source(path, sources, entry=item.id, stage="snapshot"):
            item = review_items.normalize_times(item, zone)
            try:
                record_assets, origin = retain_record_assets(item, status, sources, image_root=image_root)
                validate_body_inputs(item, record_assets)
                summary = card_entry(item, members, names, zone)
            except (UnicodeError, TypeError, ValueError, OSError, RuntimeError) as error:
                sources.skipped(path, item.id, error, stage="summary")
                unavailable_cards.add(item.key)
                summary = card_entry(replace(item, title='Card unavailable', log=(),
                                             answer_time=question_path.NO_ANSWER_TIME), members, names, zone)
            else:
                sources.loaded(path, item.id, stage="summary")
                assets.update(record_assets)
                if isinstance(origin, new_item_dialog.ReviewSubmission):
                    submission_keys[origin.request_id] = item.key
            if listed_in_review(item):
                entries.append(summary)
            records[item.key] = item
    browser = change_page.ReviewBrowser(token, initial)
    settings = conf.read('review_links')
    words_rows = settings.whole('review_words_rows')
    refresh_seconds = settings.number('page_refresh_seconds')
    request_timeout = settings.whole('page_request_timeout_seconds')
    delivery_window = record_table.delivery_window_seconds(settings)
    card_motion = page_frame.CardMotion.read(settings)
    undo_enabled = settings_page.undo_seconds(root, settings) > 0
    later = record_table.park_settings(settings)
    title_limit = conf.read_or_repository('production').whole('question_title_max_chars')
    log_max_height = record_table.log_max_height_rem(settings)
    return ReviewSnapshot('', records, entries, members, browser, words_rows, refresh_seconds, request_timeout,
                          card_motion, assets, zone, sources.before_read, later, names, log_max_height,
                          unavailable_cards=frozenset(unavailable_cards), title_limit=title_limit,
                          undo_enabled=undo_enabled, delivery_window_seconds=delivery_window,
                          submission_keys=submission_keys)


@item_changes.session
def assemble_snapshot(root: Path, prepared: PreparedReviewQuestions) -> ReviewSnapshot:
    sources, zone, actions, read_at = prepared.sources, prepared.zone, prepared.actions, prepared.read_at
    if item_changes.moved():
        # One index of the List serves this build. A write after these stamps starts the next build.
        track_list_folders(sources)
        item_changes.drop_index()
    members = actions.members
    sources.extend(urgency.state_dir().glob('*.json'))
    with (change_review.supplied_reviewed_ranges(prepared.change_ranges),
          review_items.supplied_efficiency_ledgers(prepared.efficiency_indexes)):
        items, numbered_reviews, list_publication = snapshot_review_records(
            root, members, zone, sources, questions=prepared.questions, efficiency_ledgers=prepared.efficiency_ledgers)
    track_list_folders(sources)
    notices_before_handoffs = len(sources.notices)
    keys = answer_sources.ReviewHandoffKeys.from_items(items, sources)
    handoff_index = the_list.ReviewHandoffIndex(zone)
    handoff_rows = keys.read(sources, zone, handoff_index)
    items = answer_sources.project_review_handoffs(items, keys, handoff_rows, zone, members, sources)
    handoffs = (SnapshotListHandoffs(keys, handoff_rows, list_publication.investigation_history, item_changes.shown_changes())
                if len(sources.notices) == notices_before_handoffs and len(keys.reports) == len(items)
                else NoSnapshotListHandoffs.UNAVAILABLE)
    end_build_step("handoffs")
    snapshot = card_snapshot(root, members, zone, items, sources)
    end_build_step("cards")
    with (change_review.supplied_reviewed_ranges(prepared.change_ranges),
          review_items.supplied_efficiency_ledgers(prepared.efficiency_indexes)):
        list_records = publish_list_records(root, snapshot.records, members, zone, sources, numbered_reviews,
                                            list_publication, handoff_index)
    end_build_step("List records")
    snapshot = replace(snapshot, read_at=read_at, notices=tuple(sources.notices.values()),
        source_checks=sources.checks(), list_handoffs=handoffs,
        numbered_reviews=numbered_reviews,
        list_detail_records=list_records.details, list_detail_sources=list_records.sources,
        item_targets=list_records.item_targets, saved_links=list_records.saved_links)
    complete = pack_complete_snapshot(snapshot, prepared.started)
    end_build_step("page")
    if sources.pending_loads and not actions.unavailable:
        # Review reads card details only when the user opens the card.
        retained = sources.failed_reads | {
            review_items.stage_label(review_items.source_path(item), item.id, "details") for item in items}
        try:
            review_save_bug.finish_snapshot(retained, read_at)
        except (OSError, ValueError, RuntimeError):
            logging.getLogger(__name__).warning("Could not clear unused Review sources.")
    return complete


def saved_question_checks(checks: record_store.SourceChecks, question: Path,
                          stamps: Mapping[Path, FileStamp]) -> record_store.SourceChecks:
    """Account for atomic replacements that the saved Question read already includes."""
    folders = dict(checks.entries)
    receipts = state_root() / '.list-exchanges'
    index = the_list.handoff_index_path()
    for path, stamp in stamps.items():
        if not stamp[2] or path.parent not in folders:
            continue
        receipt = path.parent == receipts and path.suffix == '.saved'
        if path not in (question, index) and not receipt:
            continue
        replacements = {path.name: stamp[2]}
        if receipt:
            # Filing the receipt also creates its reservation and lock.
            for sibling in (path.with_suffix(''), path.with_suffix('.lock')):
                if inode := source_stamp(sibling)[2]:
                    replacements[sibling.name] = inode
        entries = dict(folders[path.parent])
        entries.update(replacements)
        folders[path.parent] = frozenset(entries.items())
    return replace(checks, entries=folders)


def list_handoff_path(path: Path, root: Path, index: Path) -> bool:
    if path == index:
        return True
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    return (len(parts) in (2, 3) and parts[1] == 'list'
            and (len(parts) == 2 or re.fullmatch(r'L[1-9][0-9]*\.md', parts[2]) is not None))


def only_list_handoffs(snapshot: ReviewSnapshot, moved: Mapping[Path, FileStamp]) -> bool:
    if not moved or snapshot.partial or isinstance(snapshot.list_handoffs, NoSnapshotListHandoffs):
        return False
    root, index = record_store.list_root(), the_list.handoff_index_path()
    if not all(list_handoff_path(path, root, index) or (path == root and index in moved) for path in moved):
        return False
    # The items hold the changes. The short refresh does not read the change cards again.
    return snapshot.list_handoffs.changes == item_changes.shown_changes()


@record_store.shared_record_folders()
def refresh_list_handoffs(snapshot: ReviewSnapshot, moved: Mapping[Path, FileStamp], *, review_root: Path) -> ReviewSnapshot:
    """Read the List links again and project only cards with changed handoff inputs."""
    started, read_at = time.perf_counter(), time.time()
    previous = snapshot.list_handoffs
    assert isinstance(previous, SnapshotListHandoffs)
    sources = ReviewSourceStamps()
    sources.extend(moved)
    root = record_store.list_root()
    if root in moved:
        # The atomic handoff index write also changes the state folder stamp.
        before, after = snapshot.source_checks.entries.get(root), sources.entries.get(root)
        allowed = {path.name for path in the_list.handoff_index_files()}
        if before is None or after is None or any(name not in allowed for name, _ in before ^ after):
            raise ValueError('A source outside the List changed in the state folder.')
    publication = ListReviewPublicationInputs.read()
    history = previous.investigation_history
    numbered = snapshot.numbered_reviews
    new_links = publication.investigation_history.keys - history.keys
    if new_links:
        owners = tuple(sorted({staff.StaffId(key.split('/')[1]) for key in new_links}))
        completed = review_items.investigation_items(
            snapshot.members, owners=owners, zone=snapshot.zone, sources=sources, states=(ReviewState.DONE,),
            history=review_items.LinkedInvestigationHistory(new_links))
        if added := [item for item in completed if item.key in new_links]:
            current = [item for item in numbered if item.key in new_links and item.state is not ReviewState.DONE]
            retained = tuple(item for item in numbered if item.key not in new_links)
            ordered = review_items.ordered(
                review_items.with_later([*current, *added], sources, zone=snapshot.zone), sources, snapshot.zone)
            numbered = (*retained, *ordered)
        history = review_items.LinkedInvestigationHistory(history.keys | new_links)
    handoff_index = the_list.ReviewHandoffIndex(snapshot.zone)
    rows = previous.keys.read(sources, snapshot.zone, handoff_index)
    replaced_list_folder = any(path != root and path.name == 'list' and stamp[:3] != snapshot.source_stamps[path][:3]
                               for path, stamp in moved.items())
    updated: dict[str, ReviewItem] = {}
    for key, item in snapshot.records.items():
        source = item.source
        explicit = (source.record.list_destination if isinstance(source, review_items.InvestigationSource)
                    else investigation.NoListDestination.ABSENT)
        direct_row_moved = (isinstance(explicit, ListDestination)
                            and list_records.folder(explicit.keeper) / f'L{explicit.number}.md' in moved)
        if (rows.get(key) == previous.rows.get(key) and not direct_row_moved
                and not (replaced_list_folder and (key in rows or isinstance(explicit, ListDestination)))):
            continue
        fresh = answer_sources.apply_review_handoff(item, previous.keys.exchanges.get(key, ''),
            rows.get(key, answer_sources.ReviewHandoffRows()), snapshot.zone, snapshot.members, sources, strict=True)
        if fresh is not item:
            updated[key] = fresh
    records = {**snapshot.records, **updated} if updated else snapshot.records
    published = publish_list_records(
        review_root, records, snapshot.members, snapshot.zone, sources, numbered, publication, handoff_index)
    if sources.notices:
        raise ValueError('A List handoff source could not be read.')
    # Keep the stamps from before the read. Another write during the read will trigger the next update.
    stamps = {**sources.before_read, **snapshot.source_stamps, **moved}
    folders = {**snapshot.source_checks.entries, **sources.entries}
    for path in moved.keys() - sources.entries.keys():
        _ = folders.pop(path, None)
    fresh = replace(snapshot, records=records, source_stamps=stamps, source_checks=replace(snapshot.source_checks, entries=folders),
                    list_handoffs=replace(previous, rows=rows, investigation_history=history), numbered_reviews=numbered,
                    list_detail_records=published.details, list_detail_sources=published.sources,
                    item_targets=published.item_targets, saved_links=published.saved_links, saved_list_records={})
    if not updated:
        return (fresh if fresh.item_targets == snapshot.item_targets
                else pack_complete_snapshot(replace(fresh, read_at=read_at), started))
    entries = {entry['key']: entry for entry in snapshot.entries}
    for key, item in updated.items():
        if not listed_in_review(item):
            _ = entries.pop(key, None)
        elif key not in snapshot.unavailable_cards:
            entries[key] = card_entry(item, snapshot.members, snapshot.names, snapshot.zone)
        else:
            raise ValueError('A List handoff changed an unavailable Review card.')
    return pack_complete_snapshot(replace(fresh, entries=[entries[key] for key in records if key in entries],
                                          read_at=read_at), started)


class ReviewStarting(ValueError):
    """The worker still builds the first Review snapshot."""


def snapshot_deadline() -> float:
    """Give one save or read its total time to wait for the Review snapshot."""
    return time.monotonic() + SNAPSHOT_WAIT_SECONDS


class SnapshotNotReady(ValueError):
    """The first build for this List has not ended. No save has started."""


@dataclass(frozen=True)
class SnapshotUnavailable:
    """No complete snapshot has passed its first read."""


@dataclass(frozen=True)
class ReviewRecordNotPublished:
    """The response has no published record for this save."""


@dataclass(frozen=True)
class UnknownSubmittedReviewType:
    """Review has no record from which to read the submitted type."""


@dataclass(frozen=True)
class ConfirmedReviewDetail:
    body: str
    revision: str


@dataclass(frozen=True)
class ClosedReviewDetail:
    pass


@dataclass(frozen=True)
class ReviewDetailUnavailable:
    pass


ReviewActionDetail = ConfirmedReviewDetail | ClosedReviewDetail | ReviewDetailUnavailable
ReviewActionDelivery = change_page.MessageDelivery | change_page.NoMessageDelivery | review_actions.ListFeedbackDelivery


class ReviewActionResult(NamedTuple):
    delivery: ReviewActionDelivery
    answer: str


def _file_nothing() -> ReviewRecordNotPublished:
    """The action has no answer to file on the List."""
    return ReviewRecordNotPublished()


@dataclass(frozen=True)
class ReviewActionSave:
    """The action result before Review publishes the record."""
    delivery: ReviewActionDelivery
    answer: str
    words_saved: bool
    # The caller files the answer on the List after it releases its locks. A repeated answer files it again.
    # The result is the item that the caller publishes again.
    file_answer: Callable[[], ReviewItem | ReviewRecordNotPublished] = field(default=_file_nothing, kw_only=True)


class ResponseDeliveryReservation(Enum):
    NOT_TRACKED = "not tracked"


type ReserveResponseDelivery = Callable[[Path, str], None] | Literal[ResponseDeliveryReservation.NOT_TRACKED]


@dataclass(frozen=True)
class ReviewSave:
    """The saved record, its published version and any message to deliver."""
    delivery: ReviewActionDelivery
    answer: str
    version: str
    item: ReviewItem | ReviewRecordNotPublished
    submitted_type: ReviewType | UnknownSubmittedReviewType
    words_saved: bool
    detail: ReviewActionDetail = field(default_factory=ReviewDetailUnavailable)

@dataclass(frozen=True)
class PublishedSubmission:
    """A native Send retained in the current snapshot."""
    saved: review_submissions.SavedSubmission
    item: ReviewItem
    version: str
    members: staff.StaffSnapshot

    @property
    def key(self) -> str:
        return self.item.key


class ReviewWorkerStopped(BaseException):
    """Bypass the Exception handler in stable_list_read so a view change cannot restart the worker."""


@dataclass
class ReviewSnapshotCache:
    """Publish complete snapshots from one background worker and retain the last good snapshot."""
    root: Path
    interval: float = 0.5
    start_worker: bool = True
    initialize_on_start: bool = False
    staff_scope: Callable[[], AbstractContextManager[None]] = field(default=nullcontext, kw_only=True)
    # The live console writes one line for each worker build: its count, seconds, CPU seconds and cause (List 1104).
    report: Callable[[str], None] | None = field(default=None, kw_only=True)
    watch: SourceWatch | StampPolling = field(default=StampPolling.ACTIVE, kw_only=True)
    on_review_publication: Callable[[], None] = field(default=lambda: None, kw_only=True)
    # Only the Review worker calls this before it reads a new List view.
    before_new_view: Callable[[], None] = field(default=lambda: None, kw_only=True)
    question_queue: review_items.QuestionQueueCache = field(default_factory=review_items.QuestionQueueCache, init=False)
    _builds: int = field(default=0, init=False)
    _last_observed_view: record_store.ListView = field(default_factory=record_store.list_view, init=False)
    _snapshot: ReviewSnapshot | SnapshotUnavailable = field(default_factory=SnapshotUnavailable,init=False)
    _condition: threading.Condition = field(default_factory=threading.Condition,init=False)
    _save_lock: threading.Lock = field(default_factory=threading.Lock,init=False)
    _wake: threading.Event = field(default_factory=threading.Event,init=False)
    _stop: threading.Event = field(default_factory=threading.Event,init=False)
    _busy: bool = field(default=False,init=False)
    _first_build_failed: bool = field(default=False, init=False)
    _news_waits_for_first_build: bool = field(default=False, init=False)
    _initialization_requested: bool = field(default=False,init=False)
    _generation: int = field(default=0,init=False)
    # The start used the fact of an earlier proof move, so the server must look at the notes after the start.
    reply_proof_check_due: bool = field(default=False, init=False)
    readers: PageReaders = field(default_factory=PageReaders, init=False)
    _checked_saves: int = field(default=0, init=False)
    _check_failed: bool = field(default=False, init=False)
    _idle_build: bool = field(default=False, init=False)
    _thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self._thread = threading.Thread(target=self._update,name='review-snapshot',daemon=True)
        self.readers.review.wake_watch = self._notify_watch
        if self.initialize_on_start:
            try:
                with admission.operation(wait=False) as entered:
                    if entered is admission.Admission.ADMITTED and staff.is_owner():
                        self.reply_proof_check_due = review_submissions.reply_proofs_moved()
                        if not self.reply_proof_check_due:
                            _ = review_submissions.move_reply_proofs(
                                review_submissions.LocalProofMove(self.root), dry_run=False)
            except (OSError, ValueError, update_registration.RegistrationFailure) as error:
                raise OSError("Cannot start Review links because the reply proof move failed."
                              + review_submissions.proof_failure_detail(error)) from None
        elif (self.root/change_page.CONSOLE_FOLDER/change_browser.MANIFEST).exists():
            self._initialization_requested = True
            try:
                with self.staff_scope():
                    self.readers.review.last_build = time.monotonic()
                    self._snapshot = self._build_from_stores()
            except Exception as error:
                logging.getLogger(__name__).warning('Review snapshot: %s', error)
        if self.start_worker:
            self.start()

    def start(self) -> None:
        if self.initialize_on_start and isinstance(self._snapshot, SnapshotUnavailable):
            self._initialization_requested = True
            self._request_check()
        self._thread.start()

    def _request_check(self) -> None:
        self._wake.set()
        self.wake_for_check()

    def wake_for_check(self) -> None:
        """Check the stamps without requesting a full build."""
        self.readers.review.ready.set()
        self._notify_watch()

    def _notify_watch(self) -> None:
        if isinstance(self.watch, SourceWatch):
            self.watch.notify()

    def await_first_build(self) -> None:
        """Allow a short first build to finish before the browser needs a retry."""
        with self._condition:
            if isinstance(self._snapshot, SnapshotUnavailable) and self._thread.is_alive() and self.initialize_on_start:
                self.readers.start_order.need(StartJob.REVIEW)
                # A failed build waits for the idle deadline until a page reads.
                self.readers.review.read()
                if not self._condition.wait_for(
                        lambda: isinstance(self._snapshot, ReviewSnapshot) or self._first_build_failed
                        or not (self._busy or self._wake.is_set()),
                        timeout=0.5):
                    raise ReviewStarting()
                if self._first_build_failed:
                    raise ValueError('The Review snapshot is not available.')

    def get(self) -> ReviewSnapshot:
        """Read a card or link without waiting for a source check."""
        self.readers.review.read()
        return self.retained()

    def for_card(self, key: str, *,
                 linked: list_records.ScannedListRow | ListReviewCopySelection = ListReviewCopySelection.BY_KEY
                 ) -> ReviewSnapshot:
        """Use the publication when available. Keep an early read local to this request."""
        if isinstance(self.published(), ReviewSnapshot):
            return self.retained()
        # The List decision readers do not capture a stamp before they read the item.
        if re.fullmatch(r'(?:efficiency|proposal)/[^/]+/L[1-9][0-9]*', key):
            raise SnapshotNotReady()
        with self.staff_scope(), item_changes.named((key,)), list_records.held_list_items():
            members = staff.snapshot()
            zone = user_zone()
            sources = ReviewSourceStamps()
            # A List registration can keep the key of the old question file.
            files = (linked.item.id + '.md',) if isinstance(linked, list_records.ScannedListRow) else ()
            copies = review_items.records_by_key(self.root, key, members, sources=sources, question_files=files)
            if not copies or sources.card_read_failed(key):
                raise SnapshotNotReady()
            if (key.startswith('question/') and all(item.state is ReviewState.DONE for item in copies)
                    and not re.fullmatch(r'question/[^/]+/L[1-9][0-9]*[.]md', key)):
                raise SnapshotNotReady()
            reports = [item for item in copies if isinstance(item.source, review_items.InvestigationSource)]
            if any(item.state is ReviewState.DONE and isinstance(item.times.later, datetime) for item in reports):
                # The full build retains the original completed report before it applies Later.
                raise SnapshotNotReady()
            cards = current_cards(copies, reports, sources, zone)
            index = the_list.ReviewHandoffIndex(zone)
            items = answer_sources.apply_review_handoffs(cards, zone, members=members, sources=sources, index=index)
            snapshot = card_snapshot(self.root, members, zone, items, sources)
            numbered = tuple(item for item in copies if numbered_review(item))
            keys: set[ListReviewKey] = {key}
            for item in numbered:
                if isinstance(scope := report_review_source(item), ListReportReview):
                    keys.add(scope)
            links = resolve_list_reviews({}, ListReviewKeys(frozenset(keys), frozenset()), members=members,
                                         mode=ListReviewReadMode.FILL_MISSING, read=lambda _: numbered)
            details = project_list_details(links, snapshot.records, members, zone, sources, index)
            completed = tuple(item for item in copies if item.state is ReviewState.DONE)
            return replace(snapshot, numbered_reviews=numbered, completed_copies=completed,
                           list_detail_records=details, item_targets=card_links.CardLinks(members))

    def read_news(self) -> None:
        """Wait for the check that ends a quiet period. Only one request at a time waits for the first build."""
        reader = self.readers.review
        with self._condition:
            reader.read()
            resumed = reader.resumed
            if reader.checked >= resumed or not self._thread.is_alive():
                return
            first_build = isinstance(self._snapshot, SnapshotUnavailable)
            if first_build:
                if self._news_waits_for_first_build:
                    return
                self._news_waits_for_first_build = True
            try:
                if first_build and not self._initialization_requested:
                    self._initialization_requested = True
                    self._request_check()
                _ = self._condition.wait_for(
                    lambda: reader.checked >= resumed or self._stop.is_set(), timeout=10)
            finally:
                if first_build:
                    self._news_waits_for_first_build = False

    def current(self) -> ReviewSnapshot:
        """Wait for one source check after a save before listing open items."""
        with self._condition:
            snapshot = self.get()
            saves = self.readers.saves
            if self._checked_saves < saves and self._thread.is_alive():
                self.wake_for_check()
                _ = self._condition.wait_for(
                    lambda: self._checked_saves >= saves or self._stop.is_set(), timeout=5)
                return self.retained()
            return snapshot

    def check_pending(self, snapshot: ReviewSnapshot) -> bool:
        with self._condition:
            reader = self.readers.review
            return (self._check_failed or self._checked_saves < self.readers.saves
                    or reader.checked < reader.resumed or snapshot is not self._snapshot)

    def defer_studio_comparison(self) -> bool:
        """Skip the temporary disk inputs while Review checks a save for an active reader."""
        with self._condition:
            return (self._checked_saves < self.readers.saves and not self._check_failed
                    and (self._initialization_requested or isinstance(self._snapshot, ReviewSnapshot))
                    and self._thread.is_alive() and not self._stop.is_set() and self.readers.review.active())

    def _finish_check(self, saves: int, resumed: int, *, failed: bool = False, published: bool = False) -> None:
        """Wake Studio when a save check ends or Review recovers."""
        if failed:
            wake_studio = not self._check_failed and self._checked_saves < self.readers.saves
        else:
            wake_studio = published or self._checked_saves < saves or self._check_failed
        self._checked_saves = saves
        self._check_failed = failed
        self.readers.review.checked = resumed
        self._condition.notify_all()
        self.readers.start_order.finish(StartJob.REVIEW)
        if wake_studio:
            self.on_review_publication()

    def retained(self) -> ReviewSnapshot:
        """Read without marking a reader. Only the first publication for a List view can delay this read."""
        return self._wait_for_snapshot(snapshot_deadline())

    def _wait_for_snapshot(self, deadline: float) -> ReviewSnapshot:
        """Wait for a snapshot of the present List view. If the view changes, wait again until the same deadline."""
        with self._condition:
            while isinstance(current := self.published(), SnapshotUnavailable):
                view = record_store.list_view()
                remaining = deadline - time.monotonic()
                if self._stop.is_set() or remaining <= 0 or not self._thread.is_alive():
                    raise SnapshotNotReady('The Review snapshot is not available.')
                self.readers.start_order.need(StartJob.REVIEW)
                if isinstance(self._snapshot, ReviewSnapshot) or (not self._busy and not self.initialize_on_start):
                    self._initialization_requested = True
                    self._request_check()
                ready = self._condition.wait_for(
                    lambda: self._stop.is_set() or isinstance(self.published(), ReviewSnapshot)
                    or (not self._busy and not self._wake.is_set()),
                    timeout=remaining)
                if ready and isinstance(self.published(), SnapshotUnavailable) and record_store.list_view() == view:
                    raise SnapshotNotReady('The Review snapshot is not available.')
            return current

    @contextmanager
    def _saving(self, deadline: float) -> Generator[ReviewSnapshot]:
        """Hold the save lock with the present snapshot. Wait only without the lock, because the worker publishes under it."""
        while True:
            _ = self._wait_for_snapshot(deadline)
            with self._save_lock:
                if isinstance(current := self.published(), ReviewSnapshot):
                    yield current
                    return

    def published(self) -> ReviewSnapshot | SnapshotUnavailable:
        """Return the present snapshot at once. Use this under the save lock, because the worker publishes under it."""
        with self._condition:
            if isinstance(self._snapshot, ReviewSnapshot) and self._snapshot.list_view != record_store.list_view():
                return SnapshotUnavailable()
            return self._snapshot

    def invalidate(self) -> None:
        """Ask for a build. Before the first snapshot, keep the running build and ask for one more after it."""
        with self._condition:
            self._initialization_requested = True
            if isinstance(self._snapshot, ReviewSnapshot):
                self._generation += 1
            self._request_check()

    def studio_inline_body(self, snapshot: ReviewSnapshot, key: str, studio_item: str) -> tuple[bytes, str]:
        """Read a filed refusal if the background snapshot still shows it as unfiled."""
        refusal = re.fullmatch(r'question/[^/]+/question-[^/]+-refusal-(?:[a-f0-9]{32}|[a-f0-9]{64})\.md', key)
        try:
            retained = snapshot.records.get(key)
            if refusal and (retained is None or not studio_question_at(retained, studio_item)):
                raise LookupError('This question is no longer open on this item.')
            return snapshot.list_inline_body(self.root, key, studio_item), snapshot.version
        except LookupError as unavailable:
            if refusal is None or not snapshot.version:
                raise
            with self._saving(snapshot_deadline()) as current, self.staff_scope():
                members = staff.snapshot()
                sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
                try:
                    retained = current.records.get(key) or review_items.read_reply_target(self.root, key, members)
                    source = retained.source
                    if not isinstance(source, review_items.QuestionSource) or 'permission_refusals' not in source.record.item:
                        raise unavailable
                    item = review_items.read_current(self.root, retained, members, sources=sources)
                except review_items.ReviewRecordMissing as error:
                    raise unavailable from error
                if not studio_question_at(item, studio_item):
                    raise unavailable
                fresh = self.publish_item(current, key, item, members, stamps=sources.before_read)
                return fresh.list_inline_body(self.root, key, studio_item), fresh.version

    def failure_card_label(self, key: str) -> str:
        """Use the card title when Review still has it."""
        with self._condition:
            current = self._snapshot
        if isinstance(current, ReviewSnapshot) and key in current.records:
            item = current.records[key]
            if item.id and item.id != key:
                return f'{item.id} · {item.title} ({key})'
            return f'{key} · {item.title}'
        return key

    def save(self, body: str, status: change_page.DeliveryStatus, *, request: str = "",
             reserve_response_delivery: ReserveResponseDelivery = ResponseDeliveryReservation.NOT_TRACKED) -> ReviewSave:
        """Serialize Review writes and publish the saved record before returning."""
        deadline = snapshot_deadline()
        _ = self.retained()
        fields = review_fields(body)
        saved, file_answer, selected = self._save_record(fields, status, request, reserve_response_delivery, deadline)
        if file_answer is _file_nothing:
            return saved
        published = False
        try:
            # The other saves do not wait for the List filing.
            filed = file_answer()
            if isinstance(filed, ReviewRecordNotPublished):
                return saved
            try:
                with self._saving(deadline) as current:
                    members = staff.snapshot()
                    sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
                    item = review_items.read_current(self.root, filed, members, sources=sources)
                    version = self.publish_item(current, fields['row'][0], item, members, stamps=sources.before_read,
                                                selected=selected).version
                    published = True
                    return replace(saved, version=version, item=item)
            except Exception as error:
                logging.getLogger(__name__).warning('Review filed %s. Publication will retry: %s', filed.key, error)
                return saved
        finally:
            # A filing that fails can also change the page.
            if published:
                self.wake_for_check()
            else:
                self.invalidate()

    def _save_record(self, fields: dict[str, list[str]], status: change_page.DeliveryStatus, request: str,
                     reserve_response_delivery: ReserveResponseDelivery, deadline: float
                     ) -> tuple[ReviewSave, Callable[[], ReviewItem | ReviewRecordNotPublished], ReviewItem | None]:
        """Save and publish the record, and ask for a page build. Return the List filing for the caller."""
        key = fields['row'][0]
        with self._saving(deadline) as current:
            selected: ReviewItem | None = None
            try:
                with suppress(review_items.ReviewRecordChanged):
                    selected = studio_action_review(self.root, current, fields)
                action = submit_snapshot(self.root, current, fields, status, selected=selected,
                                         reserve_response_delivery=reserve_response_delivery, request=request)
            except review_items.ReviewRecordChanged:
                try:
                    if key in current.records:
                        _ = self.publish_record(current, key)
                except Exception as error:
                    logging.getLogger(__name__).warning('Review conflict publication for %s: %s', key, error)
                finally:
                    self.invalidate()
                raise
            answer = action.answer
            version = current.version
            if 'studio_item' in fields:
                self.invalidate()
                return (ReviewSave(action.delivery, answer, version, ReviewRecordNotPublished(), ReviewType.CHANGE,
                                   words_saved=action.words_saved, detail=ClosedReviewDetail()),
                        action.file_answer, selected)
            detail: ReviewActionDetail = ReviewDetailUnavailable()
            item: ReviewItem | ReviewRecordNotPublished = ReviewRecordNotPublished()
            retained = selected or current.records.get(key)
            if retained is None:
                # A delivery retry can succeed after the action removes the row.
                self.invalidate()
                kind = UnknownSubmittedReviewType()
                return (ReviewSave(action.delivery, answer, version, item, kind,
                                   words_saved=action.words_saved, detail=ClosedReviewDetail()),
                        action.file_answer, selected)
            try:
                if selected is None:
                    updated, item = self.publish_record(current, key)
                else:
                    members = staff.snapshot()
                    sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
                    item = review_items.read_current(self.root, selected, members, sources=sources)
                    updated = self.publish_item(current, key, item, members, stamps=sources.before_read,
                                                selected=selected)
                version = updated.version
                if not isinstance(item, ReviewItem) or not shows_on_review(item) or review_items.on_list(item):
                    detail = ClosedReviewDetail()
                elif fields['outcome'][0] not in ('question', 'feedback', 'validate'):
                    detail = ClosedReviewDetail()
                else:
                    item = review_items.normalize_times(item, updated.zone)
                    assets: dict[str, str] = updated.assets
                    if item.state == ReviewState.DONE:
                        assets = {}
                        retain_asset(item, assets)
                    question_route = (change_browser.shown_question_route(item.source.record, updated.members)
                                      if isinstance(item.source, review_items.QuestionSource)
                                      else change_browser.QuestionRouteReading.RESOLVE)
                    copy = list_review_copy(item) if selected is not None else ListReviewCopySelection.BY_KEY
                    view = ReviewBodyView.STUDIO_QUESTION if selected is not None else ReviewBodyView.TABLE
                    rendered = updated.render_body(item, assets, view=view, list_copy=copy,
                        list_action=copy if isinstance(copy, str) else '', list_item=fields.get('list_item', [''])[0],
                        question_route=question_route)
                    if rendered != CARD_ERROR:
                        studio_target = (review_actions.studio_question_target(item)
                                         if selected is not None and studio_question_open(item) else NoStudioQuestion.ABSENT)
                        revision = record_revision(item, assets, updated.members, question_route=question_route,
                                                   studio_target=studio_target)
                        if fields['outcome'][0] == 'question':
                            rendered = updated.with_summary(item, rendered)
                        detail = ConfirmedReviewDetail(rendered.decode(), revision)
                if (isinstance(item, ReviewItem) and isinstance(item.source, review_items.ChangeSource)
                        and fields['outcome'][0] in ('works', 'not works')):
                    answer = item.source.row.get('Verdict') or answer
            except Exception as error:
                logging.getLogger(__name__).warning('Review saved %s. Publication will retry: %s', key, error)
                self.invalidate()
            else:
                if fields['outcome'][0] == 'answer':
                    self.wake_for_check()
                else:
                    self.invalidate()
            return (ReviewSave(action.delivery, answer, version, item, retained.type,
                               words_saved=action.words_saved, detail=detail),
                    action.file_answer, selected)

    def publish_delivery_result(self, key: str) -> None:
        """Publish the delivery result before reporting that delivery ended."""
        with self._save_lock:
            current = self.published()
            if isinstance(current, SnapshotUnavailable):
                self.invalidate()
                return
            if key not in current.records:
                return
            try:
                _ = self.publish_record(current, key)
            except Exception:
                self.invalidate()
                raise
            self.wake_for_check()

    def publish_record(self, current: ReviewSnapshot, key: str, *,
                       members: staff.StaffSnapshot | None = None
                       ) -> tuple[ReviewSnapshot, ReviewItem | ReviewRecordNotPublished]:
        """Replace or remove one record while serving the previous version to readers."""
        if members is None:
            members = staff.snapshot()
        sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
        try:
            item: ReviewItem | ReviewRecordNotPublished = review_items.read_current(
                self.root, current.records[key], members, sources=sources)
        except (FileNotFoundError, review_items.ReviewRecordMissing):
            item = ReviewRecordNotPublished()
        return self.publish_item(current, key, item, members, stamps=sources.before_read), item

    def create_submission(
        self, request: (new_item_dialog.NewItemRequest | new_item_dialog.UnverifiedDraftRetry
                        | review_submissions.ListDraftSend), *,
        screenshot: new_item_dialog.SubmissionScreenshot = new_item_dialog.NO_PAGE_SCREENSHOT,
        limits: new_item_dialog.NewItemLimits | None = None,
        capture_requested: bool = False,
        refusal: record_store.SubmissionError | None = None,
        capture_intent: new_item_dialog.SubmissionCaptureIntent = new_item_dialog.NoDeferredCapture.ABSENT,
        capture_target: new_item_dialog.ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget
        = new_item_dialog.NoBoundCaptureTarget.UNBOUND,
        initial_delivery: review_submissions.InitialDelivery | review_submissions.NoInitialDelivery
        = review_submissions.NO_INITIAL_DELIVERY,
    ) -> PublishedSubmission:
        """File the new record and publish it from its exact native path."""
        with self._saving(snapshot_deadline()) as current:
            remote_staff = not staff.is_owner()
            members = staff.snapshot()
            with (staff.supplied_snapshot(members) if remote_staff else nullcontext(), ExitStack() as filing):
                def select_type(item: new_item_dialog.NewItemRequest) -> None:
                    if item.kind == new_item_dialog.SubmissionKind.BUG:
                        filing.enter_context(investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT))
                    elif item.kind == "enhancement":
                        filing.enter_context(investigation.file_for_list(investigation.InvestigationPurpose.ENHANCEMENT))
                    elif item.kind == "feature":
                        filing.enter_context(investigation.file_for_list(investigation.InvestigationPurpose.FEATURE))
                    elif item.kind == "task":
                        filing.enter_context(investigation.file_for_list(investigation.InvestigationPurpose.TASK))
                    elif item.kind == new_item_dialog.SubmissionKind.INVESTIGATION:
                        filing.enter_context(investigation.file_for_list(
                            investigation.InvestigationPurpose.LIST_INVESTIGATION))

                if isinstance(request, review_submissions.ListDraftSend):
                    prepare = request.prepare

                    def prepare_typed_draft(submission_limits: new_item_dialog.NewItemLimits
                                            ) -> review_submissions.ListDraftFiling:
                        draft = prepare(submission_limits)
                        select_type(draft.request)
                        return draft

                    request = replace(request, prepare=prepare_typed_draft)
                elif isinstance(request, new_item_dialog.NewItemRequest):
                    select_type(request)
                saved = review_submissions.submit(request, members=members, limits=limits, screenshot=screenshot,
                                                  capture_requested=capture_requested, refusal=refusal,
                                                  capture_intent=capture_intent, capture_target=capture_target,
                                                  initial_delivery=initial_delivery)
            if not remote_staff:
                members = staff.snapshot()
            path = saved.path
            stamps = {source: source_stamp(source) for source in (path, path.parent)}
            try:
                if (isinstance(saved.record, investigation.Investigation) and saved.record.belongs_on_list
                        or saved.kind is new_item_dialog.SubmissionKind.PROPOSAL):
                    with staff.supplied_snapshot(members):
                        review_actions.ensure_submission_list_item(saved.address)
                    stamps[path] = source_stamp(path)
                projected = review_items.submission_item(saved, members)
                previous_key = current.submission_keys.get(saved.request_id, projected.key)
                previous = current.records.get(previous_key)
                if isinstance(projected.source, review_items.ProposalSource) and previous is not None:
                    projected = replace(projected, queue_after=previous.queue_after)
                sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
                item = review_items.read_current(self.root, projected, members, sources=sources)
                origin = review_items.submission_origin(item)
                if not isinstance(origin, new_item_dialog.ReviewSubmission) or origin.request_id != saved.request_id:
                    raise review_actions.ReviewActionChanged('The saved Review item changed.')
                fresh = self.publish_item(current, item.key, item, members, stamps={**sources.before_read, **stamps},
                                          replaced_key=previous_key)
            finally:
                self.invalidate()
            return PublishedSubmission(saved, item, fresh.version, members)

    def attach_page_screenshot(self, saved: review_submissions.SavedSubmission, image: bytes) -> bool:
        """Add the screenshot to the native record and refresh its Review card."""
        with self._save_lock:
            if review_submissions.attach_page_screenshot(saved.key, image):
                self._publish_submission_evidence(saved.request_id)
                return True
            return False

    def attach_deferred_page_screenshot(self, target: new_item_dialog.ScopedSubmissionKey,
                                        image: new_item_dialog.PageScreenshot) -> review_submissions.ScreenshotAttachment:
        """Attach a deferred screenshot and publish the updated Review card."""
        with self._save_lock:
            attached = review_submissions.attach_submission_screenshot(target, image)
            if attached is not review_submissions.ScreenshotAttachment.UNAVAILABLE:
                self._publish_submission_evidence(target.request_id)
            return attached

    def publish_submission_evidence(self, request_id: str) -> None:
        """Publish evidence added to an existing submission."""
        with self._save_lock:
            self._publish_submission_evidence(request_id)

    def _publish_submission_evidence(self, request_id: str) -> None:
        try:
            current = self.published()
            if isinstance(current, SnapshotUnavailable):
                return
            key = current.submission_keys.get(request_id)
            if key is not None:
                _ = self.publish_record(current, key, members=current.members)
        finally:
            self.invalidate()

    def publish_item(self, current: ReviewSnapshot, key: str, item: ReviewItem | ReviewRecordNotPublished,
                     members: staff.StaffSnapshot, *, stamps: Mapping[Path, FileStamp] | None = None,
                     replaced_key: str = '', selected: ReviewItem | None = None) -> ReviewSnapshot:
        """Insert, replace or remove one retained record."""
        started = time.perf_counter()
        records = dict(current.records)
        assets = current.assets.copy()
        asset_keys = (key, 'image:'+key, 'submission:'+key, 'question-delivery:'+key)
        previous_key = replaced_key or key
        previous = records.get(previous_key)
        if previous_key != key:
            _ = records.pop(previous_key, None)
        for removed in {previous_key, key}:
            for asset in (removed, 'image:'+removed, 'submission:'+removed, 'question-delivery:'+removed):
                _ = assets.pop(asset, None)
        submission_keys = current.submission_keys.copy()
        if previous is not None:
            previous_origin = review_items.submission_origin(previous)
            if isinstance(previous_origin, new_item_dialog.ReviewSubmission):
                _ = submission_keys.pop(previous_origin.request_id, None)
        names = staff_names.StaffNames(members)
        sources = ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
        prior_list_records = current.list_detail_records
        if selected is not None:
            prior_list_records = {key: selected, **prior_list_records}
            if isinstance(scope := report_review_source(selected), ListReportReview):
                prior_list_records = {scope: selected, **prior_list_records}
        # A filing after the first publication can find that the card is already gone.
        question = next((review_items.source_path(review) for review in (previous, item)
                         if isinstance(review, ReviewItem) and isinstance(review.source, review_items.QuestionSource)), None)
        numbered = current.numbered_reviews
        if isinstance(item, ReviewItem) and isinstance(item.source, review_items.QuestionSource):
            path = review_items.source_path(item)
            saved_question = item
            numbered = tuple(saved_question if row.key == previous_key and review_items.source_path(row) == path else row
                             for row in numbered)
        list_records, item = saved_list_reviews(self.root, current, prior_list_records, {key, previous_key},
                                                item, members, current.zone, sources)
        saved_list_records = {identity: list_records[identity] for identity in current.saved_list_records
                              if identity in list_records}
        saved_list_records.update({identity: review for identity, review in list_records.items()
                                   if review is not current.list_detail_records.get(identity)})
        if (selected is not None and previous is not None and isinstance(item, ReviewItem)
                and review_items.source_path(previous) != review_items.source_path(selected)):
            item = pick_list_review((item,), members, retained=previous) or item
        if isinstance(item, ReviewRecordNotPublished) or (
                item.state == ReviewState.DONE and (
                    not review_items.on_list(item) and review_items.pending_list_move(item) is investigation.NoListMove.ABSENT
                    and not (isinstance(item.source, review_items.InvestigationSource)
                             and isinstance(item.source.record.list_destination, ListDestination))
                    and not (item.type in review_items.QUESTION_TYPES
                             and any(review_items.list_move_event(event) for event in item.log)))):
            _ = records.pop(key, None)
            entries = [entry for entry in current.entries if entry['key'] not in (key, previous_key)]
            record_version = key
        else:
            item = review_items.normalize_times(item, current.zone)
            record_assets, origin = retain_record_assets(item, change_page.DeliveryStatus(self.root), sources)
            assets.update(record_assets)
            # A delivery receipt can change the source directory without changing the record.
            if (stamps is not None and previous_key == key and previous == item and members == current.members
                    and key not in current.unavailable_cards and list_records == current.list_detail_records
                    and all(assets.get(asset) == current.assets.get(asset) for asset in asset_keys)):
                return current
            records[key] = item
            if isinstance(origin, new_item_dialog.ReviewSubmission):
                submission_keys[origin.request_id] = key
            validate_body_inputs(item, record_assets)
            if listed_in_review(item):
                updated_entry = card_entry(item, members, names, current.zone)
                entries = [updated_entry if entry['key'] == previous_key else entry for entry in current.entries
                           if entry['key'] != key or key == previous_key]
                if not any(entry['key'] == key for entry in entries):
                    entries.append(updated_entry)
            else:
                entries = [entry for entry in current.entries if entry['key'] not in (key, previous_key)]
            record_version = repr((item, tuple(assets.get(asset) for asset in asset_keys)))
        version = hashlib.sha256((current.version+record_version).encode()).hexdigest()[:20]
        checks = current.source_checks.merged(sources.checks())
        if stamps and question is not None:
            checks = saved_question_checks(checks, question, stamps)
        fresh = pack_snapshot(replace(current, version=version, members=members, names=names, records=records, assets=assets, entries=entries,
                                      source_stamps={**current.source_stamps, **(stamps or {}), **sources.before_read},
                                      source_checks=checks, numbered_reviews=numbered,
                                      unavailable_cards=current.unavailable_cards-{key, previous_key},
                                      submission_keys=submission_keys, partial=True, list_detail_records=list_records,
                                      saved_list_records=saved_list_records),
                              index_json(entries), started)
        with self._condition:
            self._snapshot = fresh
            if isinstance(self.watch, SourceWatch):
                self.watch.notify()
            self.on_review_publication()
        return fresh

    def synchronize(self) -> None:
        """Let tests and shutdown observe completed background work."""
        with self._condition:
            _ = self._condition.wait_for(lambda:not self._busy and not self._wake.is_set(),timeout=30)

    def close(self) -> None:
        with self._condition:
            self._stop.set()
            self._condition.notify_all()
        self.wake_for_check()
        if self._thread.ident is not None:
            self._thread.join(5)

    @full_cleanup.PAGE_SERVER.work()
    def _timed_build(self, cause: str, build: Callable[[], ReviewSnapshot]) -> ReviewSnapshot:
        started, cpu = time.monotonic(), time.thread_time()
        self.readers.review.last_build = started
        if self._idle_build:
            cause = f"{self.readers.review.idle_cause()}, {cause}"
        steps = StartSteps(time.time_ns()) if self.report is not None and not self._builds else None
        token = review_build_steps.set(steps)
        try:
            fresh = build()
            record_build_step("clean-up")
        finally:
            review_build_steps.reset(token)
        self._builds += 1
        if self.report is not None:
            seconds, cpu_seconds = time.monotonic() - started, time.thread_time() - cpu
            parts = f": {steps.parts()}" if steps is not None else ""
            self.report(f"Review build {self._builds}: {seconds:.2f} s, CPU {cpu_seconds:.2f} s ({cause}){parts}")
        return fresh

    def _build_from_stores(self) -> ReviewSnapshot:
        return record_store.stable_list_read(self._read_stores)

    def _read_stores(self) -> ReviewSnapshot:
        worker = threading.current_thread() is self._thread
        view = record_store.list_view()
        with self._condition:
            if worker and self._stop.is_set():
                raise ReviewWorkerStopped
            previous = self._last_observed_view
            self._last_observed_view = view
        if worker and previous != view:
            # Studio reads the published snapshot. Release the lock before the render.
            self.before_new_view()
            if self._stop.is_set():
                raise ReviewWorkerStopped
            end_build_step("Studio")
        prepared = record_store.read_again_after_change(
            lambda: prepare_review_questions(self.root, question_queue=self.question_queue))
        return build_snapshot(self.root, prepared=prepared)

    def _rebuild(self, snapshot: ReviewSnapshot | SnapshotUnavailable, moved: Mapping[Path, FileStamp], *,
                 requested: bool) -> ReviewSnapshot:
        cause = f"{len(moved)} moved, first {next(iter(moved))}" if moved else "asked"
        if not requested and isinstance(snapshot, ReviewSnapshot) and only_list_handoffs(snapshot, moved):
            try:
                return self._timed_build(f"list handoffs: {cause}",
                                         lambda: refresh_list_handoffs(snapshot, moved, review_root=self.root))
            except Exception as error:
                failure = ' '.join(str(error).splitlines())
                logging.getLogger(__name__).warning('Review List handoff update (%s): %s', cause, failure)
                if self._idle_build:
                    raise
        return self._timed_build(cause, self._build_from_stores)

    def _update(self) -> None:
        if not self.readers.start_order.wait_turn(StartJob.REVIEW):
            return
        last_failure: str | None = None
        retry_build = False
        full_build_requested = False
        watched: Mapping[Path, FileStamp] = {}
        reader = self.readers.review
        while not self._stop.is_set():
            delay = reader.idle_delay()
            if delay and not self._wake.is_set():
                # Leave source events queued until the deadline or a reader arrives.
                _ = reader.ready.wait(delay)
                reader.ready.clear()
                if not self._wake.is_set() and reader.idle_delay():
                    continue
            if isinstance(self.watch, SourceWatch):
                with self._condition:
                    current = self._snapshot
                sources = current.source_stamps if isinstance(current, ReviewSnapshot) else watched
                if sources is not watched:
                    _ = self.watch.follow(sources)
                    watched = sources
                elif not delay and not self._wake.is_set():
                    if retry_build:
                        self.watch.pause(self.interval, limit=self.interval)
                    else:
                        self.watch.pause(self.interval)
                    if self.watch.needs_rearm():
                        _ = self.watch.follow(watched)
            elif not delay:
                _ = reader.ready.wait(self.interval)
            reader.ready.clear()
            if self._stop.is_set():
                return
            with self._condition:
                snapshot = self._snapshot
                generation = self._generation
                resumed = reader.resumed
                checking_saves = self.readers.saves
            try:
                if not self._wake.is_set() and reader.idle_delay():
                    continue
                moved: dict[Path, FileStamp] = {}
                if isinstance(snapshot, ReviewSnapshot) and snapshot.list_view != record_store.list_view():
                    full_build_requested = True
                elif isinstance(snapshot, ReviewSnapshot):
                    moved = snapshot.source_watch.moved()
                    if moved:
                        # A writer can publish these changes while the worker checks the stamps.
                        with self._save_lock, self._condition:
                            if self._snapshot is not snapshot:
                                self.wake_for_check()
                                continue
                    # A moved stamp that leaves every read the same takes the new stamp and keeps the snapshot.
                    if (moved and not retry_build and moved.keys().isdisjoint(snapshot.list_detail_sources)
                            and snapshot.source_checks.same_read(moved)):
                        with self._condition:
                            if self._stop.is_set():
                                return
                            if (self._snapshot is snapshot and self._generation == generation
                                    and not self._wake.is_set()):
                                self._snapshot = replace(snapshot, source_stamps={**snapshot.source_stamps, **moved})
                                self._finish_check(checking_saves, resumed)
                                continue
                with self._condition:
                    if self._stop.is_set():
                        return
                    if self._wake.is_set():
                        full_build_requested = True
                    if isinstance(snapshot, SnapshotUnavailable) and not self._initialization_requested:
                        continue
                    if isinstance(snapshot, ReviewSnapshot) and not (moved or full_build_requested or retry_build):
                        self._finish_check(checking_saves, resumed)
                        continue
                    self._idle_build = not self._wake.is_set() and not reader.active()
                    reader.last_build = time.monotonic()
                    self._wake.clear()
                    self._busy = True
                retry_build = True
                if not (self.root/change_page.CONSOLE_FOLDER/change_browser.MANIFEST).exists():
                    _ = change_page.console_folder(self.root)
                with self.staff_scope():
                    fresh = self._rebuild(snapshot, moved, requested=full_build_requested)
                with self._save_lock, self._condition:
                    if self._stop.is_set():
                        return
                    if (self._snapshot is not snapshot or self._generation != generation
                            or fresh.list_view != record_store.current_list_view()):
                        self._request_check()
                        continue
                    self._snapshot = fresh
                    self._first_build_failed = False
                    retry_build = False
                    full_build_requested = False
                    # The Review version excludes linked detail copies. Studio checks its own reads.
                    self._finish_check(checking_saves, resumed, published=True)
                last_failure = None
            except ReviewWorkerStopped:
                return
            except Exception as error:
                if retry_build and self._idle_build:
                    # The next deadline must run the full scan that reports unreadable records.
                    full_build_requested = True
                with self._condition:
                    if isinstance(self._snapshot, SnapshotUnavailable):
                        self._first_build_failed = True
                    self._finish_check(checking_saves, resumed, failed=True)
                failure = ' '.join(str(error).splitlines())
                if failure != last_failure:
                    logging.getLogger(__name__).warning('Review snapshot update: %s', failure)
                    last_failure = failure
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()


def page_url() -> str:
    _ = change_page.console_folder(review_link.review_root().resolve())
    return PAGE_PATH


def waiting_items(request: console.NewsRequest, *, snapshot: ReviewSnapshot | None = None) -> frozenset[str]:
    if snapshot is None:
        records = request.shared(review_items.read_open)
    else:
        now = datetime.now(snapshot.zone)
        records = (item for item in snapshot.records.values() if item.for_you(now))
    return frozenset(item.key+'/'+item.times.revision for item in records
                     if listed_in_review(item))


def legacy_url(path: str, query: str) -> str:
    filters = dict(parse_qsl(query, keep_blank_values=True))
    filters['type'] = ('investigation' if path.endswith('investigations.html') else
                       'question' if path.endswith('questions.html') or filters.get('type') == 'questions' else 'change')
    if filters['type'] == 'investigation':
        filters['legacy'] = 'investigation'
    elif filters['type'] == 'change':
        del filters['type']
        if any(filters.get(name) for name in ('item', 'row', 'jump')):
            filters['legacy'] = 'change'
    return PAGE_PATH + ('?' + urlencode(filters) if filters else '')


LEGACY_NUMBER = re.compile(r"(?:[^/]+/)?[IC]\d+", re.IGNORECASE)


def legacy_number_item(root: Path, reference: str, legacy: str, snapshot: ReviewSnapshot) -> ReviewItem | None:
    """Select an exact completed key first, then a number that only one record has."""
    kinds = LEGACY_ITEM_TYPES.get(legacy, TYPES)
    copies = review_items.records_by_key(root, reference, snapshot.members, kinds=kinds, states=(ReviewState.DONE,))
    if exact := pick_list_review(copies, snapshot.members):
        return exact
    matches = legacy_number_matches(root, reference, snapshot, kinds)
    return next(iter(matches.values())) if len(matches) == 1 else None


def legacy_number_matches(root: Path, reference: str, snapshot: ReviewSnapshot,
                          kinds: tuple[ReviewType, ...], *, owner: str = '', source: str = '',
                          saved: Iterable[ReviewItem] = ()) -> dict[str, ReviewItem]:
    """Match a displayed number in the active and completed records."""
    def matches_owner(identity: str, wanted: str) -> bool:
        return not wanted or wanted.casefold() in (identity.casefold(), snapshot.members.page_name(identity).casefold())

    lookup = reference
    if owner and '/' not in reference and not source:
        lookup = snapshot.members.page_name(owner, owner) + '/' + reference
    completed = review_items.completed_records_by_shown_id(root, lookup, snapshot.members, kinds)
    shown = reference.casefold()
    return {item.key: item for item in chain(saved, completed, snapshot.records.values())
            if item.type in kinds and shown in (item.id.casefold(), item.id.rpartition("/")[2].casefold())
            and matches_owner(item.owner, owner) and matches_owner(item.source_unit, source)}


def legacy_completed_item(root: Path, path: str, query: str, snapshot: ReviewSnapshot) -> str:
    """Resolve a selected result from an older Change or Investigation link."""
    filters = dict(parse_qsl(query))
    reference = filters.get('item') or filters.get('row') or filters.get('jump')
    if not reference:
        return ''
    legacy = ('investigation' if path.endswith('investigations.html') else
              'change' if path.endswith('changes.html') and filters.get('type') != 'questions' else '')
    if not legacy:
        return ''
    owner = filters.get('showrunner') or filters.get('owner')
    if owner and '/' not in reference:
        reference = owner + '/' + reference
    if url := snapshot.saved_links.get(reference):
        return url
    if reference in snapshot.records:
        return ""
    if LEGACY_NUMBER.fullmatch(reference):
        item = legacy_number_item(root, reference, legacy, snapshot)
        if item is None:
            return ""
        if url := snapshot.saved_links.get(item.key):
            return url
        if item.state is not ReviewState.DONE:
            return ""
        item = review_items.apply_page_handoffs([item], snapshot.zone, members=snapshot.members)[0]
    else:
        item = completed_item(root, reference, snapshot.members, legacy=legacy)
        if item is None:
            return ""
    return snapshot.saved_links.get(item.key) or (card_url(item.key) if shows_on_review(item) else studio_report_url(item))


def records_with_shown_id(items: Iterable[ReviewItem], reference: str) -> list[ReviewItem]:
    shown_id = reference.casefold()
    return [item for item in items if item.id.casefold() == shown_id]


def completed_item(root: Path, reference: str, members: staff.StaffSnapshot, *, legacy: str,
                   allow_shown_id: bool = False, copies: tuple[ReviewItem, ...] = ()) -> ReviewItem | None:
    kinds = LEGACY_ITEM_TYPES.get(legacy, TYPES)
    found = copies or review_items.records_by_key(root, reference, members, kinds=kinds, states=(ReviewState.DONE,))
    item = pick_list_review(found, members)
    if item is None and (allow_shown_id or legacy):
        items = review_items.completed_records_by_shown_id(root, reference, members, kinds)
        if allow_shown_id:
            matches = records_with_shown_id(items, reference)
            if len(matches) == 1:
                item = matches[0]
        else:
            item = legacy_item(items, reference, legacy)
    if item is None:
        return None
    if copies:
        return answer_sources.apply_review_handoffs([item], user_zone(), members=members)[0]
    return review_items.apply_page_handoffs([item], user_zone(), members=members)[0]


def legacy_item(items: Iterable[ReviewItem], reference: str, legacy: str) -> ReviewItem | None:
    kinds = LEGACY_ITEM_TYPES.get(legacy, TYPES)
    matches = [item for item in items if item.type in kinds and reference in (item.id, item.id.rsplit('/', 1)[-1])]
    return matches[0] if len(matches) == 1 else None


def icon(kind: ReviewType) -> str:
    return '<span class="review-icon '+kind+'">'+page_frame.icon_svg(ICONS[kind])+'</span>'


def section(heading: str, text: str) -> str:
    paragraphs = change_browser.question_paragraphs(text)
    empty = '' if paragraphs else ' data-empty-review-section'
    return '<section'+empty+'><h3>'+heading+'</h3>'+paragraphs+'</section>'


def answer_section(text: str) -> str:
    return '<section><h3>Answer</h3>'+change_browser.answer_html(text)+'</section>'


def waiting_change(item: ReviewItem) -> bool:
    return item.type == ReviewType.CHANGE and item.state == ReviewState.WAITING


def assign_menu(item: ReviewItem, names: staff_names.StaffNames) -> str:
    shown = review_items.name(item.owner, names.members)
    options: list[str] = []
    for member in review_actions.approval_assignees(names.members):
        control = page_frame.send_control('', page_frame.SendTo(member.name), show_receiver=True)
        options.append(f'<option value="{html.escape(member.id, quote=True)}"{control.attributes}'
                       + f'{names.style(member.id)}>{control.label_html}</option>')
    return page_frame.action_select('assignee', 'Assign',
        f'<option value=""{names.style(item.owner)}>{html.escape(shown)} decides</option>'+''.join(options))


def words_field(identity: str, name: str, rows: int, *, placeholder: str = 'Type your words. They go with the button that you press.') -> str:
    field = html.escape(identity, quote=True)
    return (f'<label class="review-words-label" for="{field}">Your words</label>'
            + f'<textarea id="{field}" name="{name}" rows="{rows}" {pasted_image.ATTRIBUTE}="{field}" '
            + f'placeholder="{html.escape(placeholder, quote=True)}"></textarea>')


ACTION_LABELS = {'answer': 'Answer', 'validate': 'Ask showrunner to check',
              'question': 'Ask question', 'feedback': 'Send feedback', 'read': 'Mark read',
              'approve': 'Approve', 'decline': 'Decline', 'done': 'Done'}


def submitted_button(fields: dict[str, list[str]]) -> str:
    """Use the action label for older forms that did not send the button text."""
    action = fields["outcome"][0]
    if label := fields.get("button", [""])[0]:
        return label
    if action == "not works":
        return "Does not work"
    if action == "read":
        key = fields.get("row", [""])[0]
        if key.startswith(new_item_dialog.KEY_PREFIX + "question/"):
            return "Got it"
        if key.startswith("question/"):
            owner, _, name = key.removeprefix("question/").partition("/")
            if name.startswith(f"question-{owner}-review-"):
                return "Got it"
            if re.fullmatch(r"[LQ][1-9][0-9]*[.]md", name):
                for path in update_registration.list_question_paths(staff.StaffId(owner)):
                    if path.name == name and "review_submission" in update_registration.read_question_record(path, owner).item:
                        return "Got it"
    return ACTION_LABELS.get(action, action.capitalize())


def form(item: ReviewItem, browser: change_page.ReviewBrowser, words_rows: int, revision: str, *,
         owner: str = '', validator: str = '', assignment: str = '',
         receivers: Mapping[str, page_frame.SendReceiver] = NO_SEND_RECEIVERS,
         names: staff_names.StaffNames | None = None, view: ReviewBodyView = ReviewBodyView.TABLE,
         linked: change_page.LinkedChange | None = None,
         item_targets: item_links.TextLinks = item_links.NO_ITEM_TARGETS,
         item_link_location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.REVIEW_DIALOG,
         list_action: str = '', list_item: str = '') -> str:
    if view is ReviewBodyView.LIST_HISTORY:
        return ''
    inline = view is ReviewBodyView.STUDIO_INLINE
    studio_answer = view in (ReviewBodyView.STUDIO_QUESTION, ReviewBodyView.STUDIO_INLINE) and studio_question_open(item)
    if linked is None and ((review_items.on_list(item) and not studio_answer) or item.state == ReviewState.DONE):
        return ''
    fields = (linked_change_fields(item, linked, browser) if linked is not None else
              {'row': item.key, 'token': change_browser.row_token(browser, item.key), 'revision': revision})
    if list_action:
        fields['list_copy'] = list_action
        if list_item:
            fields['list_item'] = list_item
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{html.escape(value, quote=True)}">' for key, value in fields.items())
    source = item.source
    if (isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource))
            and (refusal := update_registration.refusal_card(source.record.item)) is not None):
        later = record_table.park_control('Later', field='later', action='outcome', value='later')
        tools = ('<div class="refusal-tools"><button type="button" data-refusal-ask aria-expanded="false">'
                 + 'Ask question</button>' + later + '</div>')
        receiver = receivers.get('answer', page_frame.SendWithoutName.UNAVAILABLE)
        question_receiver = receivers.get('question', page_frame.SendWithoutName.UNAVAILABLE)
        composer = ('<div data-refusal-editor hidden>' + words_field('words-' + item.key, 'feedback', words_rows)
                    + page_frame.send_button('Send question', question_receiver, 'name="outcome" value="question"')
                    + '</div>')
        later_receiver = html.escape(change_browser.receiver_field(
            receivers.get('later', page_frame.SendWithoutName.UNAVAILABLE)), quote=True)
        routes = review_toast_routes(item, names.members, receivers) if names is not None else ''
        return (f'<form method="post" data-review-form data-review-type="{item.type}" data-review-state="{item.state}"'
                + f' data-studio-later-receiver="{later_receiver}"{routes}>' + hidden
                + refusal_content(source.record.item['text'], refusal, tools=tools, receiver=receiver,
                                  link=partial(item_links.link_html, links=item_targets, location=item_link_location)) + composer
                + '<span role="status" data-send-status hidden></span></form>')
    closes: list[str] = []
    returns: list[str] = []
    labels = ACTION_LABELS.copy()
    acknowledge = (page_frame.send_button('Mark read', page_frame.SendWithoutName.SAVE_ONLY,
                                          'name="outcome" value="read"')
                   if linked is None and can_acknowledge_answer(item) else '')
    if item.type == ReviewType.RESPONSE:
        if not item.actions and not acknowledge:
            return ''
        labels.update(read='Got it', question=ASK_FOLLOW_UP_LABEL)
    elif validator:
        labels['question'] = 'Ask a question'
    actions = (linked_change_actions(item) if linked is not None else
               (('answer', 'question') if inline else ('answer',)) if studio_answer else item.actions)
    if linked is not None and not actions and not acknowledge:
        return ''
    selected = NoMatchingVerdictAction.ABSENT
    if linked is not None:
        selected = linked_verdict_action(item)
    for index, action in enumerate(actions):
        if (action == 'read' and isinstance(item.exchange_handoff, review_items.FiledReviewExchange)
                and not item.unread_answer):
            continue
        primary = index == 0 and not validator
        receiver = receivers.get(action, page_frame.SendWithoutName.UNAVAILABLE)
        if action in (page_frame.VerdictAction.WORKS, page_frame.VerdictAction.NOT_FIXED):
            with_words = (receivers.get('works-with-words', page_frame.SendWithoutName.UNAVAILABLE)
                          if action == page_frame.VerdictAction.WORKS else page_frame.SendWithoutName.UNAVAILABLE)
            button = page_frame.verdict_button(
                page_frame.VerdictItemType.CHANGE, page_frame.VerdictAction(action), primary=primary,
                selected=selected == action,
                receiver=receiver, with_words=with_words)
        else:
            style = ' class="primary"' if primary else ''
            assign = ' data-send-assignee' if action == 'approve' and assignment else ''
            with_words = receivers.get(action + '-with-words', page_frame.SendWithoutName.UNAVAILABLE)
            button = page_frame.send_button(labels[action], receiver, f'name="outcome" value="{action}"{style}{assign}',
                                            with_words=with_words)
        (returns if action == 'question' or (item.type == ReviewType.CHANGE and action in change_page.CHANGE_HANDOFFS)
         else closes).append(button)
        if action == 'approve':
            closes.append(assignment)
    later = ''
    if (linked is None and (inline or not studio_answer) and item.state not in (ReviewState.DONE, ReviewState.VALIDATING)
            and item.type != ReviewType.RESPONSE and not waiting_change(item) and not item.retry_change_ask()
            and not (item.type == ReviewType.QUESTION and (closes or returns))):
        # List 2412: a question has no Later; nate answers it at once. An unowned question keeps its only action.
        later = record_table.park_control('Later', field='later', action='outcome', value='later')
    words = ''
    if acknowledge and not (closes or returns or later):
        words = '<input type="hidden" name="feedback" value="">'
    elif closes or returns or later:
        field = 'words-'+item.key
        if item.type == ReviewType.RESPONSE:
            placeholder = 'Got it sends your words and closes the item. Ask a follow-up sends a question.'
        elif validator:
            placeholder = 'Ask the validator about this item.'
        else:
            placeholder = ''
        words = (words_field(field, 'feedback', words_rows, placeholder=placeholder) if placeholder
                 else words_field(field, 'feedback', words_rows))
        if inline and studio_answer:
            words += page_frame.SAVE_WAIT
    showrunner = (names.showrunner_kind(source.assignment.owner.showrunner_recipients)
                  if names is not None and isinstance(source, review_items.ChangeSource) else "showrunner")
    if linked is not None:
        heading = (names or staff_names.StaffNames(staff.StaffSnapshot(()))).role_label(showrunner, showrunner)
        groups = '<div class="review-actions change-actions">'
        if closes:
            groups += '<div class="review-action-group"><span>Your verdict</span><div>' + ''.join(closes) + '</div></div>'
        if returns:
            groups += ('<div class="review-action-group"><span>Sends to ' + heading + '</span><div>'
                       + ''.join(returns) + '</div></div>')
        groups += '</div>'
    elif inline:
        groups = '<div class="review-actions inline-actions">'+''.join((*closes, *returns))+later+'</div>'
    elif item.type == ReviewType.RESPONSE:
        receiver = receivers.get('question')
        label = receiver.name if isinstance(receiver, page_frame.SendTo) else owner
        shown_owner = names.html(item.owner, label) if names is not None else html.escape(label)
        groups = ('<div class="review-actions"><div class="review-action-group"><span>Closes the item</span><div>'
                  +''.join(closes)+'</div></div><div class="review-action-group"><span>Sends to '
                  +shown_owner+'</span><div>'+''.join(returns)+'</div></div></div>')
    elif validator:
        receiver = receivers.get('question')
        label = receiver.name if isinstance(receiver, page_frame.SendTo) else validator
        shown_validator = names.html(item.owner, label) if names is not None else html.escape(label)
        groups = ('<div class="review-actions"><div class="review-action-group"><span>Sends to '
                  +shown_validator+'</span><div>'+''.join(returns)+'</div></div></div>')
    else:
        heading = ''
        if item.type == ReviewType.CHANGE and returns:
            names = names if names is not None else staff_names.StaffNames(staff.StaffSnapshot(()))
            heading = 'Sends to ' + names.role_label(showrunner, showrunner)
        groups = page_frame.review_action_groups(''.join(closes), ''.join(returns), later, returning_heading_html=heading)
    routes = review_toast_routes(item, names.members, receivers, linked=linked) if names is not None else ''
    return (f'<form method="post" data-review-form data-review-type="{item.type}" data-review-state="{item.state}"'
            +routes+'>'
            +hidden+words+groups+acknowledge
            +'<span role="status" data-send-status hidden></span></form>')


def question_log_replies(item: ReviewItem, record: update_registration.QuestionRecord) -> dict[int, int]:
    """Find each answer's Ask in the Review log."""
    asks = change_page.native_asks(item.log)
    tagged = {entry.feedback_request_id: index for index, entry in enumerate(item.log)
              if index in asks and entry.feedback_request_id}
    answer_ids = {question_path.answer_log_id(identifier): index for identifier, index in tagged.items()}
    replies = {index: answer_ids[entry.feedback_request_id] for index, entry in enumerate(item.log)
               if entry.feedback_request_id in answer_ids and entry.words.startswith('Answer: ')}
    used_asks = set(replies.values())
    fields = record.item
    exchanges = fields.get('followups', [])
    positions = fields.get('reply_log_positions', {})
    if not exchanges:
        return replies
    saved_length = len(review_events.decode(fields.get('review_log', '')))
    offset = len(item.log) - saved_length
    copies = {copy.followup_index: copy.log_index for copy in item.followup_log_copies}
    unpositioned: dict[int, int] = {}
    for index, exchange in enumerate(exchanges):
        position = positions.get(str(index), -1)
        identifier = exchange.get('question_id', '')
        has_position = 0 <= position < saved_length
        if not has_position and not identifier:
            continue
        limit = offset + position if has_position else len(item.log)
        ask = tagged.get(identifier, -1)
        if ask < 0:
            candidates = [index for index, words in asks.items() if offset <= index < limit
                          and index not in used_asks and not item.log[index].feedback_request_id
                          and words.split() == exchange['followup'].split()]
            if len(candidates) == 1:
                ask, = candidates
        if not offset <= ask < limit:
            continue
        answer_words = 'Answer: ' + exchange['reply']
        if has_position:
            event = item.log[limit]
            if (limit in replies or event.words != answer_words
                    or event.feedback_request_id not in ('', question_path.answer_log_id(identifier))):
                continue
            replies[limit] = ask
            used_asks.add(ask)
            continue
        answer = copies.get(index, -1)
        if answer < 0:
            candidates = [index for index in range(ask + 1, len(item.log))
                          if item.log[index].words == answer_words and not item.log[index].feedback_request_id]
            if len(candidates) == 1:
                answer, = candidates
        if answer >= 0 and answer not in replies and answer not in unpositioned:
            unpositioned[answer] = ask
            used_asks.add(ask)
    return replies | unpositioned


def log_html(item: ReviewItem, inputs: ReviewBodyInputs, owner: str,
             filing: new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling =
                 new_item_dialog.NoCommandFiling.RECORDED) -> str:
    rows: dict[int, str] = {}
    response = item.response
    handoff = item.exchange_handoff
    filed_copies = item.filed_followup_log_indices

    def staff_html(who: str) -> str:
        label = owner if response is not None and who == item.owner else who
        if inputs.linked_change is not None:
            label = review_items.name(staff.StaffId(who), inputs.members)
        return inputs.names.html(who, label)

    def line_html(index: int | str, stamp: str, words: str, actor: str) -> str:
        return (f'<li data-log-index="{index}">'+stamp+'<span>'+pasted_image.render_joined_words(words, html.escape)
                +(' <small>— '+actor+'</small>' if actor else '')+'</span></li>')

    for index, entry in enumerate(item.log):
        if index in filed_copies:
            continue
        words = entry.words
        if isinstance(item.source, review_items.ChangeSource) and entry.who == 'nate' and words.startswith('Marked read: '):
            words = 'Marked read'
        if isinstance(handoff, review_items.FiledReviewExchange) and index in handoff.answer_events:
            words = 'Answer filed on the List'
        elif index in item.body_answer_events and words != 'Answered the question':
            words = 'Answered'
        actor = (change_page.command_filing_source_html(filing, inputs.names)
                 if index == 0 and isinstance(filing, new_item_dialog.CommandFiling)
                 else staff_html(entry.who))
        stamp = (f'<time datetime="{entry.time.isoformat()}">'
                 +entry.time.astimezone(inputs.zone).strftime('%b %d %H:%M')+'</time>')
        rows[index] = line_html(index, stamp, words, actor)
    if not isinstance(item.source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        # An empty first cell keeps the words of an undated line in their column.
        undated = [line_html(f'undated-{index}', '<span></span>', line.words, staff_html(line.who))
                   for index, line in enumerate(item.undated_log)]
        return ''.join((*reversed(rows.values()), *reversed(undated)))
    asks = change_page.native_asks(item.log)
    display_copies = {copy.log_index for copy in item.followup_log_copies}
    replies: dict[int, list[str]] = {}
    for answer, ask in question_log_replies(item, item.source.record).items():
        if ask not in rows or answer not in rows:
            continue
        if answer in display_copies:
            late = any(index > ask and item.log[index].time <= item.log[answer].time for index in asks)
        else:
            late = any(ask < index < answer for index in asks)
        if late:
            replies.setdefault(ask, []).append(rows.pop(answer))
    return ''.join(rows[index] + ''.join(replies.get(index, [])) for index in reversed(rows))


def review_receivers(item: ReviewItem, members: staff.StaffSnapshot, *,
                     question_route: change_browser.QuestionRoute | change_browser.QuestionRouteReading =
                         change_browser.QuestionRouteReading.RESOLVE) -> dict[str, page_frame.SendReceiver]:
    """Resolve the receiver for each action on the card."""
    saved = page_frame.SendWithoutName.SAVE_ONLY
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        routed = source.assignment.owner
        if item.state == ReviewState.VALIDATING:
            return {
                "question": change_browser.receiver_names(members, source.validators),
                "read": saved,
            }
        return {**change_browser.change_receivers(routed, members), "read": saved}
    if isinstance(source, review_items.QuestionSource):
        labels = {**change_browser.question_receivers(source.record, members, question_route), "read": saved}
        if item.type == ReviewType.RESPONSE:
            labels['read-with-words'] = change_browser.receiver_names(members, (item.owner,))
        return labels
    label = change_browser.receiver_names(members, (item.owner,))
    labels: dict[str, page_frame.SendReceiver] = {action: label for action in item.actions}
    labels["read"] = saved
    if isinstance(source, review_items.EfficiencySource):
        labels["decline"] = saved
    return labels


def review_action_recipients(item: ReviewItem, members: staff.StaffSnapshot) -> dict[str, tuple[staff.StaffId, ...]]:
    """Resolve the staff IDs that each action uses."""
    source = item.source
    recipients: dict[str, tuple[staff.StaffId, ...]] = {'read': (), 'later': ()}
    if item.owner:
        recipients['later-with-words'] = (item.owner,)
    if isinstance(source, review_items.ChangeSource):
        if item.state == ReviewState.VALIDATING:
            return {**recipients, 'question': source.validators}
        routed = source.assignment.owner
        return {**recipients, **{action: routed.showrunner_recipients for action in change_page.CHANGE_HANDOFFS},
                'works': change_page.verdict_recipients(routed, 'works'),
                'works-with-words': change_page.verdict_recipients(routed, 'works: words'),
                'not works': change_page.verdict_recipients(routed, 'not works')}
    if isinstance(source, review_items.QuestionSource):
        record = source.record
        owner = (record.owner,)
        recipients.update(question=owner, feedback=owner)
        if item.type == ReviewType.RESPONSE:
            recipients['read-with-words'] = owner
        if 'review_submission' in record.item:
            return {**recipients, 'answer': owner, 'followup': owner}
        try:
            scope = update_registration.question_scope(record.owner, members)
            relay = update_registration.question_relay(record, scope, update_registration.QuestionStaff.for_record(members))
        except (OSError, ValueError, ProductionRefusal, update_registration.RegistrationFailure):
            return recipients
        return {**recipients, 'answer': (change_browser.question_receiver(record.owner, 'answer', relay),),
                'followup': (change_browser.question_receiver(record.owner, 'followup', relay),)}
    recipients = {**{action: (item.owner,) for action in item.actions}, **recipients}
    if isinstance(source, review_items.InvestigationSource) and item.owner and not can_acknowledge_answer(item):
        recipients['read-with-words'] = (item.owner,)
    if isinstance(source, review_items.EfficiencySource):
        recipients['decline'] = ()
        if item.owner:
            recipients['decline-with-words'] = (item.owner,)
    return recipients


def review_toast_routes(item: ReviewItem, members: staff.StaffSnapshot,
                        receivers: Mapping[str, page_frame.SendReceiver], *,
                        linked: change_page.LinkedChange | None = None) -> str:
    """Keep stable recipients for a retry of an unsaved choice."""
    recipients = review_action_recipients(item, members)
    if linked is not None:
        recipients['not works'] = linked.fault_recipients
    labels: dict[str, str | None] = {}
    for action, route in recipients.items():
        if action == 'later':
            continue
        receiver = receivers.get(action, change_browser.receiver_names(members, route))
        if isinstance(receiver, page_frame.SendTo):
            labels[action] = receiver.name
        elif not route:
            labels[action] = None
    return (f' data-review-recipients="{html.escape(json.dumps(recipients), quote=True)}"'
            f' data-send-labels="{html.escape(json.dumps(labels), quote=True)}"')


def studio_question_receivers(target: review_actions.StudioQuestionTarget,
                              members: staff.StaffSnapshot) -> dict[str, page_frame.SendReceiver]:
    receiver = change_browser.receiver_names(members, (target.owner,))
    return dict.fromkeys(('answer', 'question', 'later'), receiver)


def read_linked_changes(root: Path, keys: set[str], members: staff.StaffSnapshot, *, zone: ZoneInfo,
                        sources: ReviewSourceStamps | None = None) -> Mapping[str, ReviewItem]:
    return {item.key: item for item in read_linked_change_candidates(
        root, frozenset(keys), members, zone=zone, sources=sources)}


def linked_change_paths(keys: frozenset[str]) -> dict[Path, set[str]]:
    if keys and item_changes.moved():
        keys = frozenset(key for key in keys if review_items.change_key(key))
        paths: dict[Path, set[str]] = {}
        with item_changes.named(keys):
            for key in keys:
                if path := item_changes.path_for(change_review.lists_directory(), key):
                    paths.setdefault(path, set()).add(key)
        return paths
    selected: dict[str, set[str]] = {}
    for key in keys:
        if match := re.fullmatch(r'([^/\\]+)/C[1-9][0-9]*', key):
            selected.setdefault(match[1], set()).add(key)
    if not selected:
        return {}
    directory = change_review.lists_directory()
    return {directory / f'{change_review.PREFIX}{owner}.md': wanted for owner, wanted in selected.items()}


def read_linked_change_candidates(root: Path, keys: frozenset[str], members: staff.StaffSnapshot, *, zone: ZoneInfo,
                                  sources: ReviewSourceStamps | None = None) -> Iterator[ReviewItem]:
    sources = ReviewSourceStamps() if sources is None else sources
    linked = sources if isinstance(sources, review_items.LinkedReviewSourceStamps) else None
    remaining = keys if linked is None else keys - linked.requested_changes
    with item_changes.named(remaining):
        changes = linked_change_paths(remaining)
        items: list[ReviewItem] = []
        if changes:
            selection = review_items.ReviewRecordPaths({path: frozenset(wanted) for path, wanted in changes.items()})
            items = [review_items.normalize_times(item, zone) for item in
                     review_items.change_items(root, members, zone=zone, sources=sources, selection=selection)]
    if linked is None:
        yield from items
        return
    linked.projected_changes.update((item.key, item) for item in items)
    linked.requested_changes.update(key for wanted in changes.values() for key in wanted)
    yield from (item for key, item in linked.projected_changes.items() if key in keys)


class NoMatchingVerdictAction(Enum):
    ABSENT = 'no matching verdict action'


def linked_verdict_action(item: ReviewItem) -> page_frame.VerdictAction | NoMatchingVerdictAction:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    verdict = change_review.current_verdict(source.row)
    if verdict.kind is change_review.ChangeVerdictKind.WORKS:
        return page_frame.VerdictAction.WORKS
    if verdict.fault_pressed:
        return page_frame.VerdictAction.NOT_FIXED
    return NoMatchingVerdictAction.ABSENT


def linked_change_state(item: ReviewItem) -> ReviewState:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    if change_review.linked_reviewed_without_works(source.row):
        return review_items.change_state(source.row | {'Verdict': ''}, source.slots)
    return item.state


def _linked_change_badge_state(item: ReviewItem) -> ReviewState:
    """Show a backfill closure as Done without changing the buttons."""
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    if change_review.current_verdict(source.row).kind is change_review.ChangeVerdictKind.BACKFILL_CLOSED:
        return ReviewState.DONE
    return linked_change_state(item)


def unread_linked_change_answers(item: ReviewItem) -> Iterator[review_events.ReviewLog]:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    log = review_items.dated_review_log(source.row.get('Review log', ''), user_zone())
    read = read_change_answers(source) if source.row.get('Verdict') and item_changes.moved() else frozenset[tuple[str, datetime]]()
    yield from (answer for answer in linked_change_answers(source, log)
                if (answer.words.removeprefix('Answer: '), answer.time) not in read
                and question_path.has_unread_answer(change_page.linked_reply_time(answer), log))


def read_change_answers(source: review_items.ChangeSource) -> frozenset[tuple[str, datetime]]:
    """Give the answers that the List item keeps as read. A change can get a verdict with no read event.

    The time separates a later answer with equal words.
    """
    key = item_changes.row_key(source.path, source.row['#'])
    holder = item_changes.holder(key)
    if holder is item_changes.NoChangeHolder.ABSENT:
        return frozenset()
    return frozenset((pair.answer.text, pair.answer.time) for pair in holder.item.filed_exchanges
                     if pair.source_key == key and isinstance(pair.answer, list_exchange.ExchangeAnswer)
                     and pair.answer.read is list_exchange.AnswerRead.READ and isinstance(pair.answer.time, datetime))


def linked_change_answer(item: ReviewItem) -> review_events.ReviewLog | None:
    return max(unread_linked_change_answers(item), key=lambda event: event.time, default=None)


def change_feedback_ids(source: review_items.ChangeSource) -> set[str]:
    key = item_changes.row_key(source.path, source.row['#'])
    holder = item_changes.holder(key)
    if holder is item_changes.NoChangeHolder.ABSENT:
        return set()
    return set(cast(list[str], holder.item.record_details[key].get('feedback_ids', [])))


def linked_change_answers(source: review_items.ChangeSource,
                          log: tuple[review_events.ReviewLog, ...]) -> list[review_events.ReviewLog]:
    question = source.slots.question
    feedback_reply = (change_page.logged_linked_reply(log, question)
                      if isinstance(question, change_page.CompletedFeedback) else None)
    moved = item_changes.moved()
    if moved:
        feedback_ids = change_feedback_ids(source)
    else:
        feedback_ids = {event.feedback_request_id for event in log
                        if event.feedback_request_id and event.words.casefold().startswith('feedback: ')}
    answers: list[review_events.ReviewLog] = []
    in_feedback = False
    for event in log:
        words = event.words.casefold()
        if not moved and event.who == 'nate' and words.startswith('question: '):
            in_feedback = False
        # Feedback with a delivery key from Changes does not ask for a reply.
        elif (not moved and event.who == 'nate' and words.startswith('feedback: ')
              and not event.feedback_request_id.startswith(change_page.REVIEW_DELIVERY_KEY_PREFIX)):
            in_feedback = True
        if event.words.startswith('Answer: ') and event != feedback_reply:
            identity = change_page.linked_reply_id(event)
            if identity not in feedback_ids and (identity or not in_feedback):
                answers.append(event)
    if isinstance(question, change_page.AnsweredQuestion) and not isinstance(question, change_page.CompletedFeedback):
        answer_id = question_path.answer_log_id(question.question_id)
        if isinstance(source.answered_at, datetime) and change_page.logged_linked_reply(log, question) not in answers:
            answers.append(review_events.ReviewLog(source.answered_at, source.answered_by,
                           'Answer: ' + question.answer, answer_id))
    return answers


def withdrawn_change(item: ReviewItem) -> bool:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    return source.row.get('Verdict') == change_review.WITHDRAWN


def linked_change_actions(item: ReviewItem) -> tuple[str, ...]:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    if not isinstance(source.assignment.production, Path) or withdrawn_change(item):
        return ()
    state = linked_change_state(item)
    if state in (ReviewState.DONE, ReviewState.WAITING):
        return ('works', 'not works', 'feedback')
    if state is ReviewState.VALIDATING:
        question = () if isinstance(source.slots.question, change_page.OpenQuestion) else item.actions
        return ('works', 'not works', 'feedback', *question)
    if state is ReviewState.OPEN and item.state is ReviewState.DONE:
        return ('works', 'not works', 'validate', 'feedback', 'question')
    return item.actions


def linked_change_receivers(item: ReviewItem, members: staff.StaffSnapshot,
                            target: change_page.LinkedChange) -> dict[str, page_frame.SendReceiver]:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    return {**review_receivers(item, members),
            'feedback': change_browser.receiver_names(members, source.assignment.owner.showrunner_recipients),
            'not works': change_browser.receiver_names(members, target.fault_recipients)}


def linked_change_fields(item: ReviewItem, target: change_page.LinkedChange,
                         browser: change_page.ReviewBrowser) -> dict[str, str]:
    return {'row': item.key, 'token': change_browser.row_token(browser, item.key),
            'revision': linked_change_revision(item, target), 'studio_item': f'{target.keeper}/{target.item}',
            'fault_recipients': fault_recipients_field(target)}


def fault_recipients_field(target: change_page.LinkedChange) -> str:
    """Name the recipients of "Not works" by ID. A page can have no name for a recipient."""
    return ' '.join(target.fault_recipients)


def linked_change_revision(item: ReviewItem, target: change_page.LinkedChange, *, with_recipients: bool = False) -> str:
    """Identify the facts of a change on its item. A form from before List 6410 has the owner and the producer too."""
    if not with_recipients:
        target = replace(target, owner=staff.StaffId(''), producer=staff.StaffId(''))
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    slots = source.slots
    question, validation = slots.question, slots.validation
    # Delivery can finish without changing the exchange shown on the card.
    if isinstance(question, change_page.OpenQuestion):
        question = replace(question, delivery=change_page.NoDelivery())
    if isinstance(validation, change_page.DeliveryIntent):
        validation = change_page.ValidationRequested(validation.attempt, validation.feedback)
    item = replace(item, source=replace(source, slots=replace(slots, question=question, validation=validation)))
    revision = hashlib.sha256(repr((record_revision(item, {}), target)).encode()).hexdigest()[:16]
    return MOVED_CHANGE_REVISION + revision if item_changes.moved() else revision


@item_changes.session
def linked_change_exchange(item: ReviewItem, source: review_items.ChangeSource, inputs: ReviewBodyInputs,
                           link: Callable[[str], str] = str) -> str:
    question = source.slots.question
    feedback = question if isinstance(question, change_page.CompletedFeedback) else None
    if isinstance(question, (change_page.OpenFeedback, change_page.CompletedFeedback)):
        question = change_page.NoQuestion()
    log = review_items.dated_review_log(source.row.get('Review log', ''), inputs.zone)
    feedback_reply = change_page.logged_linked_reply(log, feedback) if feedback is not None else None
    questions: list[tuple[str, datetime | None]] = []
    question_ids: dict[str, int] = {}
    legacy_questions: dict[str, int] = {}
    preceding_questions: dict[review_events.ReviewLog, int] = {}
    preceding = None
    feedback_ids: set[str] = change_feedback_ids(source) if item_changes.moved() else set()
    for entry in log:
        if entry.feedback_request_id in feedback_ids:
            preceding = None
            continue
        if entry.words.casefold().startswith('question: '):
            text = entry.words[len('question: '):]
            identity = entry.feedback_request_id.removeprefix(change_page.RETAINED_QUESTION_PREFIX)
            preceding = question_ids.get(identity)
            if preceding is None:
                preceding = len(questions)
                questions.append((text, entry.time))
            if identity:
                question_ids[identity] = preceding
            else:
                legacy_questions[text] = preceding
        elif preceding is not None and entry.words.startswith('Answer: '):
            preceding_questions[entry] = preceding
    if isinstance(question, (change_page.OpenQuestion, change_page.AnsweredQuestion)):
        current = question_ids.get(question.question_id, legacy_questions.get(question.text))
        if current is None:
            current = len(questions)
            questions.append((question.text, source.handed_at))
        question_ids[question.question_id] = current
    else:
        current = None

    # Match saved IDs before using log order for older entries.
    recorded_answers = linked_change_answers(source, log)
    answers = {question_ids[identity]: entry for entry in recorded_answers
               if (identity := change_page.linked_reply_id(entry)) in question_ids}
    if current is not None and isinstance(question, change_page.AnsweredQuestion):
        if (saved_reply := change_page.logged_linked_reply(log, question)) is not None and saved_reply in recorded_answers:
            answers[current] = saved_reply
    keyed_questions = set(question_ids.values())
    for entry in recorded_answers:
        identity = change_page.linked_reply_id(entry)
        preceding = preceding_questions.get(entry)
        if (entry not in answers.values() and identity not in question_ids and preceding is not None
                and (not identity or preceding not in keyed_questions)):
            _ = answers.setdefault(preceding, entry)

    def time(stamp: question_path.AnswerTime | None) -> str:
        if not isinstance(stamp, datetime):
            return ''
        return f'<time datetime="{stamp.isoformat()}">{stamp.astimezone(inputs.zone):%b %d %H:%M %Z}</time>'

    unread_replies = set(unread_linked_change_answers(item))

    def answer_html(text: str, stamp: question_path.AnswerTime, author: staff.StaffId, *, unread: bool = False) -> str:
        answerer = author or item.owner
        who = inputs.names.html(answerer, review_items.name(answerer, inputs.members))
        marker = ' <span class="question-unread">Unread</span>' if unread else ''
        return f'<h3>Answer from {who}{marker}</h3>' + time(stamp) + change_browser.answer_html(text)

    body: list[str] = []
    matched = set(answers.values())
    for entry in recorded_answers:
        if entry not in matched and entry in unread_replies:
            body.append(answer_html(entry.words.removeprefix('Answer: '), entry.time, staff.StaffId(entry.who), unread=True))
    for index, (text, asked) in enumerate(questions):
        body.append('<h3>Question from nate</h3>' + time(asked) + change_browser.answer_html(text))
        if (answer := answers.get(index)) is not None:
            body.append(answer_html(answer.words.removeprefix('Answer: '), change_page.linked_reply_time(answer),
                                    staff.StaffId(answer.who), unread=answer in unread_replies))
        elif isinstance(question, change_page.AnsweredQuestion) and index == current:
            body.append(answer_html(question.answer, source.answered_at, source.answered_by))
    if feedback is not None:
        body.append('<h3>Feedback from nate</h3>' + time(source.handed_at) + change_browser.answer_html(feedback.text))
        if feedback_reply is not None:
            body.append(answer_html(feedback_reply.words.removeprefix('Answer: '), feedback_reply.time,
                                    staff.StaffId(feedback_reply.who)))
        else:
            body.append(answer_html(feedback.answer, source.answered_at, source.answered_by))
    if (target := inputs.linked_change) is not None:
        authors = dict(target.answerers)
        for saved in target.shown_questions:
            body.append('<h3>Question from nate</h3>' + time(datetime.fromisoformat(saved.asked_at))
                        + change_browser.answer_html(saved.words))
            if saved.answer is not None:
                body.append(answer_html(saved.answer.text, datetime.fromisoformat(saved.answer.answered_at),
                                        authors.get(saved.question_id, saved.recipient_id(target.keeper)),
                                        unread=saved.question_id in target.unread_questions))
    return '<section class="page-question" data-change-exchange>' + ''.join(map(link, body)) + '</section>' if body else ''


def shown_filed_followups(item: ReviewItem, *, studio_card: bool) -> frozenset[int]:
    filed = item.exchange_handoff
    return (filed.filed_followup_indices if isinstance(filed, review_items.FiledReviewExchange)
            and not (studio_card and filed.hides_card) else frozenset())


def question_body(question: update_registration.OutstandingItem, filed_followups: frozenset[int], *,
                  heading: str = "Question", read_only: bool = False,
                  link: Callable[[str], str] = str) -> str:
    """Render the question with its List links when targets are available."""
    body_question = question.copy()
    if filed_followups:
        body_question['followups'] = [pair for index, pair in enumerate(question.get('followups', ()))
                                      if index not in filed_followups]
    text = question.get('question', '')
    if (refusal := update_registration.refusal_card(question)) is not None:
        followups = change_browser.followup_sections(body_question, link)
        return refusal_content(question['text'], refusal, link=link) + followups
    if ('permission_refusals' in question
            and (refused := update_registration.refused_command_text(text, refusal=True)) is not None):
        # A card saved before the refusal card fields keeps its command in the closed detail.
        body = (link(change_browser.question_paragraphs(refused.before))
                + page_frame.refused_command_detail(refused.command, tool=refused.tool)
                + link(change_browser.question_paragraphs(refused.after))
                + change_browser.followup_sections(body_question, link))
        return f'<section><h3>{html.escape(heading)}</h3>' + body + '</section>'
    ask = question['parts']['ask'] if 'parts' in question else change_browser.question_text(question)[0]
    if 'parts' in question:
        body_question['text'] = ask
    content, choices = change_browser.render_question_parts(body_question, link)
    if read_only:
        choices = choices.replace('<input type="radio"', '<input type="radio" disabled')
    lead = link(change_page.review_text_html(ask, inline=True))
    return f'<section><h3>{heading}</h3>'+lead+content+choices+'</section>'


def details(item: ReviewItem, inputs: ReviewBodyInputs, *,
            list_copy: ListReviewCopy | ListReviewCopySelection = ListReviewCopySelection.BY_KEY,
            list_action: str = '', list_item: str = '',
            question_route: change_browser.QuestionRoute | change_browser.QuestionRouteReading =
                change_browser.QuestionRouteReading.RESOLVE) -> str:
    destination = list_destination(item)
    names = inputs.names
    source = item.source
    linked = inputs.linked_change
    owner = owner_name(item, inputs.members)
    validator = owner if item.state == ReviewState.VALIDATING and isinstance(source, review_items.ChangeSource) else ''
    handoff = ''
    exchange = ''
    filed = item.exchange_handoff
    inline = inputs.view is ReviewBodyView.STUDIO_INLINE
    studio_card = inputs.view in (ReviewBodyView.STUDIO_QUESTION, ReviewBodyView.STUDIO_INLINE)
    link_location = (item_links.ItemLinkLocation.STUDIO_DIALOG if inline else item_links.ItemLinkLocation.STUDIO_PAGE)
    question_location = link_location if studio_card else item_links.ItemLinkLocation.REVIEW_DIALOG
    link = partial(item_links.link_html, links=inputs.item_targets, location=link_location)
    question_link = partial(item_links.link_html, links=inputs.item_targets, location=question_location)
    studio_question = studio_question_open(item)
    filed_followups = shown_filed_followups(item, studio_card=studio_card)
    response = item.response
    origin = review_items.submission_origin(item)
    filing = (new_item_dialog.command_filing(origin.notice) if isinstance(origin, new_item_dialog.ReviewSubmission)
              else new_item_dialog.NoCommandFiling.RECORDED)
    if isinstance(source, review_items.QuestionSource) and question_route is change_browser.QuestionRouteReading.RESOLVE:
        question_route = change_browser.shown_question_route(source.record, inputs.members)
    studio_target = (review_actions.studio_question_target(item) if studio_card and studio_question
                     else NoStudioQuestion.ABSENT)
    revision = ('' if linked is not None else
                record_revision(item, inputs.assets, inputs.members, question_route=question_route, studio_target=studio_target))
    receivers = (linked_change_receivers(item, inputs.members, linked) if linked is not None else
                 studio_question_receivers(studio_target, inputs.members)
                 if isinstance(studio_target, review_actions.StudioQuestionTarget)
                 else review_receivers(item, inputs.members, question_route=question_route))
    actions = '' if studio_question and not studio_card else form(
        item, inputs.browser, inputs.words_rows, revision, owner=owner, validator=validator,
        receivers=receivers, names=names, view=inputs.view, linked=linked, list_action=list_action, list_item=list_item,
        item_targets=inputs.item_targets, item_link_location=question_location,
        assignment=assign_menu(item, names) if 'approve' in item.actions else '')
    if actions and isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)) and 'refusal_card' in source.record.item:
        question = source.record.item.copy()
        question['followups'] = [pair for index, pair in enumerate(question.get('followups', ()))
                                 if index not in filed_followups]
        body = change_browser.followup_sections(question, question_link)
    elif response is not None:
        body = link(section(change_page.filing_words_heading('You asked', filing, names), response.question))
        hides_answer = (isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource))
                        and len(source.record.item.get('followups', ())) - 1 in filed_followups)
        if not hides_answer:
            timestamp = ''
            if response.answered_at is not None:
                time = review_items.aware(response.answered_at, inputs.zone).astimezone(inputs.zone)
                timestamp = f'<time datetime="{time.isoformat()}">{time:%b %d at %H:%M %Z}</time>'
            body += link('<section class="response-answer"><h3>Answer from '
                     +names.html(item.owner, owner)+'</h3>'+timestamp+change_browser.answer_html(response.answer)+'</section>')
    elif isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        heading = change_page.filing_words_heading("Question", filing, names)
        body = question_body(source.record.item, filed_followups, heading=heading,
                             read_only=inputs.view is ReviewBodyView.LIST_HISTORY,
                             link=question_link)
        if isinstance(source, review_items.UnownedQuestionSource):
            body += '<p>No showrunner owns this question.</p>'
    elif isinstance(source, review_items.ChangeSource):
        row = source.row
        check = row.get('How to check', '')
        proof = row.get('What you see', '') or row.get('Proof', '')
        if validator and not proof and ' You see: ' in check:
            check, _, proof = check.partition(' You see: ')
        body = link(section('How to check', check))
        if proof.strip() or (validator and inputs.assets.get('image:'+item.key)):
            body += link(section('Proof', proof))
        question = source.slots.question
        filed_answer = (isinstance(item.exchange_handoff, review_items.FiledReviewExchange)
                        and isinstance(question, change_page.AnsweredQuestion)
                        and item.exchange_handoff.filed_slot_id == question.question_id)
        if linked is not None:
            exchange = linked_change_exchange(item, source, inputs, link)
        elif validator:
            duration = (' · Validating for <time data-validating-age datetime="'
                        +source.handed_at.isoformat()+'"></time>') if source.handed_at is not None else ''
            shown_validator = names.html(item.owner, validator)
            handoff = '<p class="review-handoff">With '+shown_validator+duration+'</p>'
            if (isinstance(question, (change_page.OpenQuestion, change_page.AnsweredQuestion)) and not filed_answer
                    and not isinstance(question, (change_page.OpenFeedback, change_page.CompletedFeedback))):
                exchange = link(section('Question for '+shown_validator, question.text))
                if isinstance(question, change_page.AnsweredQuestion):
                    exchange += link('<section><h3>Answer from '+shown_validator+'</h3>'
                                 +change_browser.answer_html(question.answer)+'</section>')
        else:
            if isinstance(question, change_page.OpenQuestion) and not isinstance(question, change_page.OpenFeedback):
                body += link(section('Question', question.text))
            elif isinstance(question, change_page.AnsweredQuestion) and not filed_answer:
                body += link(answer_section(question.answer))
        if path := inputs.assets.get('image:'+item.key):
            alt = html.escape('Screenshot: '+item.title,quote=True)
            body = ('<div class="change-text">'+body+'</div><a data-image-zoom class="change-image" href="'
                    +html.escape(path,quote=True)+'" target="_blank" rel="noopener"><img src="'
                    +html.escape(path,quote=True)+'" alt="'+alt+'"></a>')
    elif isinstance(source, review_items.InvestigationSource):
        body = link(section(change_page.filing_words_heading('You asked', filing, names), source.record.question))
        if isinstance(destination, ListDestination):
            body = f'<p><a href="{report_url(destination)}">Open List item {destination.number}</a></p>' + body
        if source.record.answer and not (isinstance(item.exchange_handoff, review_items.FiledReviewExchange)
                                         and item.exchange_handoff.filed_investigation_answer):
            body += link(answer_section(source.record.answer))
    elif isinstance(source, review_items.ProposalSource):
        heading = change_page.filing_words_heading('Proposal', filing, names)
        body = (f'<section><h3>{heading}</h3><div data-proposal-body>'
                +inputs.assets[item.key]+'</div></section>')
    else:
        body = section('Proposal', item.title)
    if not studio_card:
        body += inputs.assets.get('question-delivery:'+item.key, '')
    submission = inputs.assets.get('submission:'+item.key, '')
    if submission and isinstance(list_copy, str):
        origin = review_items.submission_origin(item)
        if isinstance(origin, new_item_dialog.ReviewSubmission):
            submission = submission_assets(item.key, origin, list_copy=list_copy)
    body += submission
    if inline:
        if not studio_question:
            return CARD_ERROR.decode()
        return '<div data-review-body>'+body+'</div>'+actions
    footer = ('' if response is not None else '<p class="review-source">Owner: '+names.html(item.owner, owner)
              +' · Source: '+names.html(item.source_unit, review_items.name(item.source_unit, inputs.members))+'</p>')
    fallback = '<section data-title-fallback hidden><h3>Item</h3><p>'+html.escape(item.title)+'</p></section>'
    log_id = html.escape('review-log-'+item.key.replace('/', '-'), quote=True)
    if linked is not None:
        filed_at = item.times.filed
        age_html = ''
        if isinstance(filed_at, datetime):
            age = max(0, int((the_list.now() - filed_at).total_seconds() // 60))
            age_label = f'{age // 1440} d' if age >= 1440 else f'{age // 60} h' if age >= 60 else f'{age} min'
            age_html = f'<time datetime="{filed_at.isoformat()}">{age_label}</time>'
        state = _linked_change_badge_state(item)
        tone = ' change-open' if state is ReviewState.OPEN else ''
        waiting = waiting_reason_html(item.waiting_why) if state is ReviewState.WAITING else ''
        meta = ('<div class="review-box-meta"><span>Change</span>'
                + names.html(item.owner, owner) + f'<span class="list-state{tone}">{state}</span>'
                + age_html + waiting + '</div>')
        log = record_table.log_panel(log_id, log_html(item, inputs, owner, filing))
        return ('<div class="studio-change-card">' + meta + '<div data-review-body>' + body + '</div>'
                + log + footer + exchange + actions + '</div>')
    if isinstance(filed, review_items.FiledReviewExchange):
        label = 'Open question' if studio_question else 'Open answer'
        target = filed_item_target(filed.destination, inputs.item_targets)
        body += '<p>' + target.review_dialog(f'{label} on List item {target.number}', only_item=False) + '</p>'
    return ('<div class="list-panel review-panel '+item.type+'"><div>'+fallback+handoff+'<div data-review-body>'+body+'</div></div>'
            +'<div class="review-log-column">'+record_table.log_panel(log_id, log_html(item, inputs, owner, filing))+exchange+'</div>'
            +actions+footer+'</div>')


def owner_name(item: ReviewItem, members: staff.StaffSnapshot) -> str:
    if isinstance(item.source, review_items.UnownedQuestionSource):
        return review_items.OWNER_UNAVAILABLE
    row = page_frame.owner_row(members, item.owner)
    return row.name if row is not None else review_items.owner_name(item.owner, members)


def render(root: Path, *, show: str = 'open') -> bytes:
    """Build a standalone page; the HTTP server uses its retained snapshot."""
    _ = change_page.console_folder(root)
    return build_snapshot(root).render(show=show)


def linked_card_reason(item: ReviewItem, members: staff.StaffSnapshot) -> str:
    """Read the waiting reason from the source of the List card, because the List page imports this page."""
    return cast(Callable[[ReviewItem, staff.StaffSnapshot], str],
                import_module("scripts.review_links.list_page").linked_card_reason)(item, members)


def render_card(snapshot: ReviewSnapshot, entry: ReviewIndexEntry, body: str, *, waiting_why: str,
                surface: CardSurface = CardSurface.REVIEW) -> bytes:
    """Serve one expanded card with its document styles."""
    if entry['state'] == ReviewState.WAITING and (waiting_why := pasted_image.without_images(waiting_why)):
        entry = {**entry, 'waitingWhy': waiting_why}
    settings = json.dumps({'entry': entry, 'titleText': change_page.CODE_SPAN.sub(r"\1", entry['title']),
                           'zone': snapshot.zone.key, 'later': dict(snapshot.later),
                           'requestTimeoutSeconds': snapshot.request_timeout_seconds,
                           'typingQuietSeconds': page_frame.typing_quiet_seconds()})
    studio_card = surface is not CardSurface.REVIEW
    overlay = ('<template data-record-overlay><article class="review-box list-table">'
               + '<div class="review-box-scroll" role="region" aria-label="Review details" tabindex="0">'
               + '<table aria-label="Review">' + CARD_COLUMNS + '</table></div></article>'
               + icon(ReviewType(entry['type'])) + '</template>' + record_table.render_inline_detail()
               + '<style>' + record_table.ITEM_VIEW_STYLE + '</style>')
    action_path = f' data-action-path="{PAGE_PATH}"' if studio_card else ''
    report = ' data-studio-report' if surface is CardSurface.STUDIO_REPORT else ''
    content = (f'<div data-review-card {snapshot.card_motion.attributes()}{action_path}{report}></div>'
               + record_table.STYLE + record_table.DATE_TIME_STYLE + STYLE + CARD_VIEW_STYLE
               + overlay + '<template data-card-body>' + body + '</template>' + page_frame.LIST_ITEM_DIALOG
               + '<div data-card-settings hidden>' + html.escape(settings) + '</div>'
               + '<script>' + record_table.DATE_TIME_SCRIPT + page_frame.MOTION_SCRIPT
               + page_frame.CARD_SUBMIT_SCRIPT + page_frame.SAVE_TIMEOUT_SCRIPT + page_frame.TYPING_QUIET_SCRIPT
               + record_table.DETAIL_SCRIPT + REVIEW_CARD_SCRIPT + CARD_VIEW_SCRIPT
               + page_frame.LIST_ITEM_DIALOG_SCRIPT + '</script>')
    # Register the load check before the title so it runs if the card body never arrives.
    start = ('<script>' + page_frame.ACTION_STATUS_SCRIPT + page_frame.DETAIL_END_SCRIPT + CARD_START_SCRIPT + '</script>').encode()
    document = change_page.document(content, 'Studio' if studio_card else 'Review card')
    return document.replace(b'<title>', start + b'<title>', 1)


def render_shell(snapshot: ReviewSnapshot, index: str, started: float, read_at: float) -> bytes:
    """Build the controls and compact index without any card body."""
    show = SHELL_SHOW
    entries = snapshot.entries
    owners = {entry['owner']:(entry['ownerName'], entry['ownerHtml']) for entry in entries}
    owners.update({entry['sourceOwner']:(entry['sourceName'], entry['sourceHtml'])
                   for entry in entries if entry['type'] == ReviewType.BUG})
    owner_chips = [record_table.Chip(f'staff:{owner}', markup or html.escape(name), owner_name=name)
                   for owner, (name, markup) in sorted(owners.items(), key=lambda pair: pair[1][0].casefold())]
    content = (record_table.STYLE+record_table.DATE_TIME_STYLE+STYLE
        +f'<div data-review data-version="{snapshot.version}" data-show="{show}" data-refresh-seconds="{snapshot.refresh_seconds}" '
        +f'data-request-timeout-seconds="{snapshot.request_timeout_seconds}" '
        +f'data-delivery-window-seconds="{snapshot.delivery_window_seconds}" '
        +f'data-undo-enabled="{str(snapshot.undo_enabled).lower()}" '
        +snapshot.card_motion.attributes()+' '
        +f'data-title-limit="{snapshot.title_limit}" data-zone="{html.escape(snapshot.zone.key, quote=True)}" '
        +f'data-later="{html.escape(json.dumps(dict(snapshot.later)), quote=True)}" '
        +f'style="--list-log-max-height:{snapshot.log_max_height_rem}rem">'
        +page_frame.title('Review', 'review', SCRIPT_VERSION, status_companion=SHELL_SEARCH)
        +SHELL_FILTERS
        +record_table.chip_row('Owner', owner_chips, 'all', encode_values=True)
        +SHELL_NOTICES
        +'<ul data-review-source-notices'+('' if snapshot.notices else ' hidden')+'>'
        +''.join('<li>'+html.escape(notice)+'</li>' for notice in snapshot.notices)+'</ul>'
        +'<button type="button" data-retry-review-read'+('' if snapshot.notices else ' hidden')+'>Retry</button>'
        +'<script type="application/json" data-review-index>'+index+'</script><script>'+CARD_REQUEST_SCRIPT+'</script>'
        +SHELL_TABLE+record_table.render_inline_detail()+page_frame.LIST_ITEM_DIALOG+'<script>'+SCRIPT+'</script>')
    return page_frame.rendered(change_page.document(content, 'Review'), started, read_at, sequence=snapshot.sequence)


def review_fields(body: str) -> dict[str, list[str]]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {'row', 'token', 'outcome', 'feedback'}
    optional = {'button', 'later', 'revision', 'assignee', 'receiver', 'request', 'retry_recipients', 'studio_item',
                'failure_attempt', 'feedback_retry', 'list_copy', 'list_item', 'fault_recipients'}
    if (not required <= fields.keys() <= required | optional
            or any(len(values) != 1 for values in fields.values())):
        raise question_record.AnswerRefused('use the answer form on this page')
    if ('list_item' in fields and 'list_copy' not in fields
            or 'list_copy' in fields and ('studio_item' in fields
                or not numbered_review_key(fields['row'][0])
                or not re.fullmatch(r'[0-9a-f]{20}', fields['list_copy'][0]))):
        raise question_record.AnswerRefused('use the answer form on this page')
    if 'request' in fields and (fields['outcome'][0] != 'later' or not send_hold.valid_hold_id(fields['request'][0])):
        raise question_record.AnswerRefused('Use the Later form on this page.')
    if 'feedback_retry' in fields and fields['feedback_retry'] != ['1']:
        raise question_record.AnswerRefused('use Retry to send the saved words')
    return fields


def repeats_response_followup(item: ReviewItem, outcome: str, words: str, status: change_page.DeliveryStatus) -> bool:
    """Keep the saved delivery when the form repeats the current follow-up."""
    source = item.source
    if outcome != 'question' or 'question' not in item.actions or not isinstance(source, review_items.QuestionSource):
        return False
    fields = source.record.item
    pending = fields.get('followup')
    if not fields.get('followups') or pending is None or pending['text'] != words.strip():
        return False
    if 'review_submission' not in fields:
        return False
    reply = update_registration.review_submission(source.record)
    path = source.record.path
    page = status.metadata_page(change_page.ReviewPage(path, path.parent, (path.stem,), ''))
    return (isinstance(page, change_page.UserQuestionPage) and page.saved.get('kind') == 'question'
            and new_item_dialog.matches_reply_reference(reply, page.saved.get('question_id', ''))
            and page.saved.get('question_text') == pending['text'])


def submit_response(item: ReviewItem, outcome: str, words: str, status: change_page.DeliveryStatus,
                    verify_revision: Callable[[], ReviewItem],
                    reserve_delivery: ReserveResponseDelivery = ResponseDeliveryReservation.NOT_TRACKED, *,
                    request: str = "",
                    ) -> ReviewActionSave:
    source = item.source
    if outcome not in item.actions or not isinstance(source, review_items.QuestionSource):
        raise question_record.AnswerRefused('Choose an action on this card.')
    scope = review_submissions.sent_question_scope(item.owner, staff.snapshot())
    if outcome == 'read' and not words.strip():
        with update_registration.outstanding_lock(update_registration.outstanding_path(scope)):
            _ = verify_revision()
            update_registration.review_sent_question(source.record, scope, 'read', '')
        return ReviewActionSave(change_page.NoMessageDelivery(), 'got it', words_saved=False)
    words = new_item_dialog.read_words(words, 'Your words')
    if outcome == 'read':
        def verify_feedback() -> ReviewItem:
            current = verify_revision()
            if callable(reserve_delivery):
                path = source.record.path
                row = path.stem
                page = change_page.ReviewPage(path, path.parent, (row,), '')
                intent = status.slots(page, row).verdict
                if not isinstance(intent, change_page.DeliveryIntent):
                    raise OSError('The Response has no saved feedback delivery intent.')
                reserve_delivery(path, intent.attempt)
            return current

        delivery, answer = review_actions.sent_question_action(item, source.record, scope, 'feedback', words, status,
                                                               verify_revision=verify_feedback)
        return ReviewActionSave(delivery, answer, words_saved=True)
    with status.locked(), update_registration.wrap_question_locks(source.record.owner):
        _ = verify_revision()
        saved = review_actions.list_question_action(source.record, 'question', words, status, source.record.owner,
                                                   request=request, verify_revision=verify_revision)
    if saved is not None:
        return ReviewActionSave(saved[0], 'follow-up sent', words_saved=True)
    delivery, _ = review_actions.sent_question_action(item, source.record, scope, 'question', words, status,
                                                      verify_revision=verify_revision)
    return ReviewActionSave(delivery, 'follow-up sent', words_saved=True)


def submit_change(root: Path, item: ReviewItem, browser: change_page.ReviewBrowser, outcome: str, words: str,
                  status: change_page.DeliveryStatus, check: Callable[[], ReviewItem], *,
                  linked: change_page.LinkedChange | None = None) -> ReviewActionSave:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    target = change_page.linked_change_actions(linked) if linked is not None else nullcontext()
    with (change_review.checked_review_write(source.path, root, check) as current, target,
          change_page.file_change_actions(review_actions.file_change_work)):
        action = (change_page.VALIDATION_QUESTION
                  if current.state == ReviewState.VALIDATING and outcome == 'question' else outcome)
        delivery = change_browser.submit_review_change(current, browser, action, words, status)
    if linked is None and isinstance(delivery, change_page.MessageDelivery) and outcome not in change_page.CHANGE_HANDOFFS:
        with review_items.after_store_write(item.key):
            change_review.record_review_log(delivery.page.review_list, delivery.row,
                                            outcome+(': '+words if words else ''), delivery.page.production)
    answer = {'validate': 'asked the showrunner to check', 'question': 'question saved',
              'feedback': 'feedback sent'}.get(outcome, outcome)
    return ReviewActionSave(delivery, answer, words_saved=bool(words.strip()))


def saved_change_feedback(status: change_page.DeliveryStatus, key: str, words: str,
                          revision: str) -> review_actions.ActionFeedbackResult | None:
    """Find the saved feedback of a form that sends again. The form has a new request; the change log has the first one."""
    index = item_changes.index()
    if key not in index.holders:
        return None
    log = review_events.decode(item_changes.cells(index.items[index.holders[key]].item, key).get('Review log', ''))
    requests = [event.feedback_request_id for event in reversed(log)
                if event.who == 'nate' and event.words.split() == ('feedback: ' + words).split()]
    confirmed: review_actions.ActionFeedbackResult | None = None
    # A save from before the move has no request, only its form.
    for request in (*filter(None, requests), ''):
        token = change_page.studio_request.set(request)
        try:
            saved = review_actions.retry_action_feedback(status, key, 'feedback', words, revision, '')
        finally:
            change_page.studio_request.reset(token)
        if isinstance(saved, review_actions.NoActionFeedbackReceipt):
            continue
        if isinstance(saved[0], change_page.MessageDelivery):
            return saved
        confirmed = confirmed or saved
    return confirmed


@contextmanager
def opened_change(root: Path, item: ReviewItem, revision: str, members: staff.StaffSnapshot) -> Generator[ReviewItem]:
    """Check a form from before the move against its old row. The item must still hold only what the move wrote."""
    if not review_items.moved_change(item.key) or revision.startswith(MOVED_CHANGE_REVISION):
        yield item
        return
    # change_move imports list_page, which imports this module.
    holds_only_the_move = cast(Callable[[list_records.ListItem, str, Path, staff.StaffSnapshot], bool],
                               import_module("scripts.production.change_move").holds_only_the_move)

    index = item_changes.index()
    if item.key not in index.holders:
        raise review_items.ReviewRecordMissing('This item is no longer on the list.')
    holder = index.items[index.holders[item.key]].item

    def old_row() -> ReviewItem:
        # The item now holds the change, so a check of the List would hide the old row.
        old = review_items.read_current(root, item, members, include_filed=True)
        if not holds_only_the_move(holder, item.key, review_items.source_path(old), members):
            raise list_records.ListError(f'{item.key}: the item holds more than the move wrote.')
        return old

    with item_changes.stored_rows():
        try:
            try:
                old = old_row()
            except list_records.ListError:
                # The first check of a press holds no lock, so a write can end during the read.
                old = old_row()
        except (review_items.ReviewRecordMissing, list_records.ListError) as error:
            raise review_actions.ReviewActionChanged(REVIEW_REVISION_CHANGED) from error
        yield old


@item_changes.session
def submit_linked_change(root: Path, browser: change_page.ReviewBrowser, fields: dict[str, list[str]],
                         status: change_page.DeliveryStatus) -> ReviewActionSave:
    key, address, outcome, words = (fields[name][0] for name in ('row', 'studio_item', 'outcome', 'feedback'))
    members = staff.snapshot()
    retained = read_linked_changes(root, {key}, members, zone=user_zone()).get(key)
    if retained is None:
        raise review_items.ReviewRecordMissing('This change is unavailable.')
    target = review_actions.read_linked_change_target(address, retained)
    revision = fields.get('revision', [''])[0]

    def validate() -> ReviewItem:
        current_members = staff.snapshot()
        item = review_items.read_current(root, retained, current_members, include_filed=True)
        with opened_change(root, item, revision, current_members) as shown:
            current_target = review_actions.read_linked_change_target(address, shown)
            signed_recipients = change_revision_matches(
                shown, revision, lambda form: linked_change_revision(form, current_target, with_recipients=True))
            if not signed_recipients and not change_revision_matches(
                    shown, revision, lambda form: linked_change_revision(form, current_target)):
                raise review_actions.ReviewActionChanged('This change changed. Check it again before saving.')
            if outcome not in linked_change_actions(shown):
                raise question_record.AnswerRefused('Choose an action on this change.')
            if outcome == 'not works':
                review_actions.require_linked_fault_target(current_target)
                # "Not works" goes to the owner and the producer of the item. The page must show the same recipients.
                if not signed_recipients and fields.get('fault_recipients') != [fault_recipients_field(current_target)]:
                    raise review_actions.ReviewActionChanged('The recipient changed. Open the change again.')
            if 'receiver' in fields:
                receivers = linked_change_receivers(shown, current_members, current_target)
                receiver = change_browser.action_receiver(receivers, outcome, words)
                if fields['receiver'][0] != change_browser.receiver_field(receiver):
                    raise review_actions.ReviewActionChanged('The recipient changed. Open the change again.')
        return item

    if outcome == 'feedback':
        retry = review_actions.retry_action_feedback(status, key, outcome, words, revision, '')
        if not isinstance(retry, review_actions.NoActionFeedbackReceipt):
            return ReviewActionSave(*retry, words_saved=True)
    if 'feedback_retry' in fields:
        if item_changes.moved() and (saved := saved_change_feedback(status, key, words, revision)) is not None:
            return ReviewActionSave(*saved, words_saved=True)
        raise question_record.AnswerRefused('No saved Review words were found.')
    item = validate()
    if outcome == 'feedback':
        delivery, answer = review_actions.linked_change_feedback(item, words, status, revision=revision, check=validate)
        return ReviewActionSave(delivery, answer, words_saved=True)
    return submit_change(root, item, browser, outcome, words, status, validate, linked=target)


def studio_action_review(root: Path, snapshot: ReviewSnapshot, fields: dict[str, list[str]]) -> ReviewItem | None:
    if 'list_copy' not in fields:
        return None
    link = ListReviewLink(fields['row'][0], ListReviewCopy(fields['list_copy'][0]))
    try:
        return snapshot.studio_list_review(root, link, fields.get('list_item', [''])[0])
    except LookupError as error:
        raise review_actions.ReviewActionChanged(REVIEW_REVISION_CHANGED) from error


def submit_snapshot(root: Path, snapshot: ReviewSnapshot, fields: dict[str, list[str]],
                    status: change_page.DeliveryStatus, *,
                    reserve_response_delivery: ReserveResponseDelivery = ResponseDeliveryReservation.NOT_TRACKED,
                    selected: ReviewItem | None = None, request: str = "") -> ReviewActionSave:
    scoped = request if request and review_items.moved_change(fields["row"][0]) else ""
    token = change_page.studio_request.set(scoped)
    try:
        return save_snapshot_action(root, snapshot, fields, status, reserve_response_delivery, selected, request)
    finally:
        change_page.studio_request.reset(token)


def save_snapshot_action(root: Path, snapshot: ReviewSnapshot, fields: dict[str, list[str]],
                         status: change_page.DeliveryStatus, reserve_response_delivery: ReserveResponseDelivery,
                         selected: ReviewItem | None, request: str) -> ReviewActionSave:
    key, token, outcome, words = (fields[field][0] for field in ('row', 'token', 'outcome', 'feedback'))
    if not secrets.compare_digest(token, change_browser.row_token(snapshot.browser, key)):
        raise question_record.AnswerRefused('row or page token does not match this page')
    if request and (delivered := review_actions.replay_list_question_action(root, key, outcome, words, request, status)) is not None:
        return ReviewActionSave(delivered, 'question sent' if outcome == 'question' else words, words_saved=True)
    if 'studio_item' in fields:
        return submit_linked_change(root, snapshot.browser, fields, status)
    revision = fields.get('revision', [''])[0]
    until = fields.get('later', [''])[0]
    retry = review_actions.retry_action_feedback(status, key, outcome, words, revision, until)
    if not isinstance(retry, review_actions.NoActionFeedbackReceipt):
        delivery, answer = retry
        return ReviewActionSave(delivery, answer, words_saved=True)
    if 'feedback_retry' in fields:
        raise question_record.AnswerRefused('No saved Review words were found.')
    if (later := review_actions.save_later_question_words(root, key, outcome, words, request, status)) is not None:
        return ReviewActionSave(*later, words_saved=True)
    selected = selected or studio_action_review(root, snapshot, fields)
    retained = selected or snapshot.records.get(key)
    if retained is None:
        raise review_items.ReviewRecordMissing('This item is no longer on the list.')

    # A page from before the removal of the unsent words list can still send this field.
    checked_recipients = fields.get('retry_recipients')
    retry_recipients = cast(object, json.loads(checked_recipients[0])) if checked_recipients is not None else None
    assignee = fields.get('assignee', [''])[0]

    def validate_revision(current: ReviewItem, members: staff.StaffSnapshot, *,
                          question_route: change_browser.QuestionRoute | change_browser.QuestionRouteReading =
                              change_browser.QuestionRouteReading.RESOLVE
                          ) -> review_actions.StudioQuestionTarget | NoStudioQuestion:
        if selected is not None:
            _ = studio_action_review(root, snapshot, fields)
        if review_items.pending_list_move(current) is not investigation.NoListMove.ABSENT:
            raise OSError(investigation.LIST_MOVE_PENDING)
        studio_open = studio_question_open(current) and outcome in ('answer', 'question', 'later')
        if review_items.on_list(current) and not studio_open:
            raise review_actions.ReviewActionChanged('Open the report on the List.')
        if current.state == ReviewState.DONE:
            raise review_actions.ReviewActionChanged('This item is already Done.')
        if checked_recipients is not None:
            routes = review_action_recipients(current, members)
            with_words = outcome+'-with-words'
            route = with_words if words.strip() and with_words in routes else outcome
            recipients = (staff.StaffId(assignee),) if outcome == 'approve' and assignee else routes.get(route)
            if recipients is None or list(recipients) != retry_recipients:
                raise review_actions.ReviewActionChanged(REVIEW_DRAFT_CHOICE_CHANGED)
        assets: dict[str, str] = {}
        try:
            retain_asset(current, assets)
        except FileNotFoundError:
            raise review_items.ReviewRecordMissing('This item is no longer on the list.') from None
        source = current.source
        if isinstance(source, review_items.QuestionSource) and question_route is change_browser.QuestionRouteReading.RESOLVE:
            question_route = change_browser.shown_question_route(source.record, members)
        studio_target = review_actions.studio_question_target(current) if studio_open else NoStudioQuestion.ABSENT
        revision = fields.get('revision', [''])[0]
        if not change_revision_matches(current, revision, lambda form: record_revision(
                form, assets, members, question_route=question_route, studio_target=studio_target)) and not (
                outcome == 'feedback' and _matches_feedback_retry(current, assets, revision, token, words, members)):
            raise review_actions.ReviewActionChanged(
                'This item changed. Check it again before saving.' if studio_open else REVIEW_REVISION_CHANGED)
        shown = fields.get('receiver')
        if shown is not None and (outcome != 'later' or studio_open):
            if outcome == 'approve' and assignee:
                receiver = change_browser.receiver_names(members, (staff.StaffId(assignee),))
            else:
                receivers = (studio_question_receivers(studio_target, members)
                             if isinstance(studio_target, review_actions.StudioQuestionTarget)
                             else review_receivers(current, members, question_route=question_route))
                receiver = change_browser.action_receiver(receivers, outcome, words)
            if shown[0] != change_browser.receiver_field(receiver):
                raise review_actions.ReviewActionChanged('This item changed. Check it again before saving.')
        return studio_target

    def validate() -> ReviewItem:
        members = staff.snapshot()
        current = review_items.read_current(root, retained, members)
        with opened_change(root, current, revision, members) as shown:
            _ = validate_revision(shown, members)
        return current

    if (isinstance(retained.source, review_items.QuestionSource) and retained.type == ReviewType.QUESTION
            and outcome in ('answer', 'feedback', 'question')):
        with (status.locked(), update_registration.outstanding_lock(
                update_registration.outstanding_path_for_owner(retained.owner))):
            members = staff.snapshot()
            item = review_items.read_current(root, retained, members)
            source = item.source
            assert isinstance(source, review_items.QuestionSource)
            route = change_browser.question_route(source.record, members)
            studio_target = validate_revision(item, members, question_route=route)

            def validate_question() -> ReviewItem:
                latest_members = staff.snapshot()
                current = review_items.read_current(root, retained, latest_members)
                current_route = (route if current == item and latest_members == members
                                 else change_browser.QuestionRouteReading.RESOLVE)
                _ = validate_revision(current, latest_members, question_route=current_route)
                return current

            if outcome not in item.actions:
                raise question_record.AnswerRefused('choose an action on this card')
            if not words.strip():
                raise question_record.AnswerRefused('enter an answer')
            action = cast(change_page.QuestionOutcome, outcome)
            if isinstance(studio_target, review_actions.StudioQuestionTarget) and outcome in ('answer', 'question'):
                delivery, answer = review_actions.save_studio_question_action(
                    item, source.record, outcome, words, status, route, studio_target, verify_revision=validate_question,
                    request=request)
                if isinstance(delivery, (review_actions.ListFeedbackDelivery, change_page.PageQuestionSend,
                                         change_page.NoMessageDelivery)):
                    return ReviewActionSave(delivery, 'question sent' if outcome == 'question' else answer,
                                            words_saved=True)
            elif outcome in ('answer', 'question') and (saved := review_actions.list_question_action(
                    source.record, outcome, words, status,
                    change_browser.question_receiver(route.owner, outcome, route.relay), request=request,
                    verify_revision=validate_question, answer_notice=change_browser.question_message(
                        outcome, route.production.name, item.title, route.relay.unit, words, item.key)
                    if outcome == 'answer' else "")) is not None:
                return ReviewActionSave(saved[0], 'question sent' if outcome == 'question' else saved[1], words_saved=True)
            elif 'review_submission' in source.record.item:
                delivery, answer = review_actions.sent_question_action(
                    item, source.record, route.production, action, words, status, verify_revision=validate_question)
            else:
                question = change_browser.WaitingQuestion(key, review_items.name(item.owner, members), source.record,
                    update_registration.question_source(route.production), item.owner, review_items.name(source.record.asker, members))

                def verify_legacy_question_revision() -> None:
                    current = review_items.read_current(root, retained, members)
                    _ = validate_revision(current, members, question_route=route)

                delivery, answer = change_browser.submit_question(
                    question, action, words, status, save=change_browser.ExactQuestionSave(verify_legacy_question_revision),
                    route=route)
            if outcome == 'question':
                if studio_target is NoStudioQuestion.ABSENT:
                    with review_items.after_store_write(item.key):
                        delivery = review_actions.track_question(delivery, key, words, status)
                return ReviewActionSave(delivery, 'question sent', words_saved=True)

        def file_answer() -> ReviewItem:
            with review_items.after_store_write(key):
                members = staff.snapshot()
                file_exchange = cast(Callable[[ReviewItem, staff.StaffSnapshot, Path], None],
                                     import_module("scripts.review_links.answer_sources").file_saved_review)
                file_exchange(review_items.read_current(root, item, members), members, root)
            return item

        return ReviewActionSave(delivery, 'feedback sent' if outcome == 'feedback' else answer,
                                words_saved=bool(words.strip()),
                                file_answer=file_answer if outcome == 'answer' else _file_nothing)

    members = staff.snapshot()
    item = review_items.read_current(root, retained, members)
    with opened_change(root, item, revision, members) as shown:
        studio_target = validate_revision(shown, members)
        # The item keeps the answer of a moved change as filed. The old card shows it as unread.
        acknowledge = outcome == 'read' and can_acknowledge_answer(shown)
    if acknowledge:
        return acknowledge_answer(root, item, validate, exact_copy=selected is not None)
    if item.type == ReviewType.RESPONSE:
        return submit_response(item, outcome, words, status, validate, reserve_response_delivery, request=request)
    if waiting_change(item):
        if outcome not in item.actions:
            raise change_page.ChangeHandoffRefused(change_page.WITH_SHOWRUNNER)
        if outcome == 'feedback':
            delivery, answer = review_actions.linked_change_feedback(item, words, status, revision=revision, check=validate)
            return ReviewActionSave(delivery, answer, words_saved=True)
    if (item.state == ReviewState.VALIDATING or item.retry_change_ask()) and outcome != 'question':
        raise change_page.ChangeHandoffRefused(change_page.WITH_SHOWRUNNER)
    if outcome == 'later':
        until = fields.get('later', [''])[0]
        if isinstance(studio_target, review_actions.StudioQuestionTarget):
            request = fields.get('request', [''])[0]
            delivery, answer = review_actions.studio_later(
                studio_target, until, words, request, status, verify_revision=validate)
        else:
            delivery, answer = review_actions.later_action(item, until, words, status,
                verify_revision=validate, root=root, feedback_revision=revision, exact_copy=selected is not None)
        return ReviewActionSave(delivery, answer, words_saved=bool(words.strip()))
    if outcome not in item.actions:
        raise question_record.AnswerRefused('choose an action on this card')
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        return submit_change(root, item, snapshot.browser, outcome, words, status, validate)
    if isinstance(source, review_items.InvestigationSource):
        delivery, answer = review_actions.investigation_action(
            item, outcome, words, status, verify_revision=validate, feedback_revision=revision,
            question_request=request, exact_copy=selected is not None)
    else:
        delivery, answer = review_actions.decision_action(
            item, outcome, words, status, assignee=assignee, verify_revision=validate, feedback_revision=revision,
            question_request=request)
    return ReviewActionSave(delivery, 'feedback sent' if outcome == 'feedback' else answer,
                            words_saved=bool(words.strip()))


def can_acknowledge_answer(item: ReviewItem) -> bool:
    source = item.source
    if isinstance(source, review_items.ChangeSource) and not isinstance(source.assignment.production, Path):
        return False
    return item.unread_answer and 'read' not in item.actions


def acknowledge_answer(root: Path, item: ReviewItem, verify_revision: Callable[[], object], *,
                       exact_copy: bool = False) -> ReviewActionSave:
    review_actions.record_action(item, item.answer_read_event, root=root, check=verify_revision, exact_copy=exact_copy)
    return ReviewActionSave(change_page.NoMessageDelivery(), 'marked read', words_saved=False)


def submit(root: Path, body: str, status: change_page.DeliveryStatus, *,
           snapshot: ReviewSnapshot | None = None) -> ReviewActionResult:
    """Save the action and return its delivery."""
    fields = review_fields(body)
    key = fields['row'][0]

    if snapshot is not None or {'receiver', 'studio_item', 'list_copy'} & fields.keys():
        saved = submit_snapshot(root, snapshot if snapshot is not None else build_snapshot(root), fields, status)
        _ = saved.file_answer()
        return ReviewActionResult(saved.delivery, saved.answer)
    browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(root)))
    if not secrets.compare_digest(fields['token'][0],change_browser.row_token(browser,key)):
        raise question_record.AnswerRefused('row or page token does not match this page')
    outcome, words = fields['outcome'][0], fields['feedback'][0]
    until = fields.get('later', [''])[0]
    retry = review_actions.retry_action_feedback(status, key, outcome, words, '', until)
    if not isinstance(retry, review_actions.NoActionFeedbackReceipt):
        return ReviewActionResult(*retry)
    if 'feedback_retry' in fields:
        raise question_record.AnswerRefused('No saved Review words were found.')
    if key.startswith('question/'):
        question_item = next((item for item in review_items.read(root, kinds=review_items.QUESTION_TYPES)
                              if item.key == key), None)
        if question_item is not None and studio_question_open(question_item) and outcome in ('answer', 'question', 'later'):
            saved = submit_snapshot(root, build_snapshot(root), fields, status)
            _ = saved.file_answer()
            return ReviewActionResult(saved.delivery, saved.answer)
        if question_item is not None and repeats_response_followup(question_item, outcome, words, status):
            raise review_actions.ReviewActionChanged(REVIEW_REVISION_CHANGED)
        if (question_item is not None and question_item.type == ReviewType.RESPONSE
                and not (outcome == 'read' and can_acknowledge_answer(question_item))):
            def validate_response() -> ReviewItem:
                current = review_items.read_current(root, question_item, staff.snapshot())
                if current != question_item:
                    raise review_actions.ReviewActionChanged(REVIEW_REVISION_CHANGED)
                return current

            saved = submit_response(question_item, outcome, words, status, validate_response)
            return ReviewActionResult(saved.delivery, saved.answer)
    else:
        question_item = None
    if outcome == 'read':
        item = question_item or next((item for item in review_items.read(root) if item.key == key), None)
        if item is not None and can_acknowledge_answer(item):
            def verify_answer() -> None:
                if review_items.read_current(root, item, staff.snapshot()) != item:
                    raise review_actions.ReviewActionChanged(REVIEW_REVISION_CHANGED)

            saved = acknowledge_answer(root, item, verify_answer)
            return ReviewActionResult(saved.delivery, saved.answer)
    if outcome == 'later' or key.startswith(('investigation/', 'proposal/', 'efficiency/')):
        item = next((item for item in review_items.read(root) if item.key == key), None)
        if item is None:
            raise question_record.AnswerRefused('this item is not on the page')
        if review_items.pending_list_move(item) is not investigation.NoListMove.ABSENT:
            raise OSError(investigation.LIST_MOVE_PENDING)
        if outcome == 'later':
            if isinstance(item.source, review_items.ChangeSource):
                source = item.source
                with status.locked():
                    path = change_routing.delivery_path(root, source.path, source.row['#'])
                    change_page.require_user_turn(change_routing.delivery_slots(path))
                    return ReviewActionResult(*review_actions.later_action(item, until, words, status))
            return ReviewActionResult(*review_actions.later_action(item, until, words, status))
        if outcome not in item.actions:
            raise question_record.AnswerRefused('choose an action on this card')
        delivery, answer = (review_actions.investigation_action(item,outcome,words,status)
                            if isinstance(item.source, review_items.InvestigationSource) else
                            review_actions.decision_action(item,outcome,words,status,assignee=fields.get('assignee', [''])[0]))
        if outcome == 'question' and isinstance(delivery, change_page.MessageDelivery):
            delivery = review_actions.track_question(delivery, key, words, status)
        return ReviewActionResult(delivery, answer)
    _ = fields.pop('later',None)
    _ = fields.pop('revision',None)
    _ = fields.pop('assignee',None)
    item = question_item
    if item is not None and item.state == ReviewState.WAITING:
        if outcome not in item.actions:
            raise question_record.AnswerRefused('choose an action on this card')
        delivery, answer = review_actions.question_action(item, cast(change_page.QuestionOutcome, outcome), words, status)
    else:
        delivery, answer = change_browser.submit(browser, urlencode({key:values[0] for key,values in fields.items()}),
                                                 status, require_question_revision=False)
    if key.startswith('question/') and outcome == 'question' and isinstance(delivery, change_page.MessageDelivery):
        delivery = review_actions.track_question(delivery, key, words, status)
    if isinstance(delivery, change_page.MessageDelivery) and not isinstance(delivery.page, change_page.UserQuestionPage):
        if outcome not in ('validate', 'feedback', 'question'):
            words = fields['feedback'][0]
            log = outcome + (': ' + words if words else '')
            change_review.record_review_log(delivery.page.review_list, delivery.row, log, delivery.page.production)
    if outcome == 'question' and isinstance(delivery, change_page.MessageDelivery) and not isinstance(
            delivery.page, (change_page.UserQuestionPage, change_page.ReviewMessagePage)):
        return ReviewActionResult(delivery, 'question saved')
    return ReviewActionResult(delivery, 'feedback sent' if outcome == 'feedback' else answer or
                              {'validate':'asked the showrunner to check', 'question':'question sent'}.get(outcome,'answer'))


QUESTION_COLOR_RULE = '.question{--type-color:#b99aff}'
REVIEW_FORM_STYLE = REFUSAL_STYLE + '''
:is([data-feedback-form],[data-review-form],.list-ask) button:disabled{opacity:.45;cursor:default}
[data-review-form] label,label.review-words-label{display:block;font-weight:600;margin-bottom:6px}
label.review-words-label{font-size:inherit;color:var(--ink)}
[data-review-form] textarea{display:block;box-sizing:border-box;width:100%;font:inherit;padding:9px 12px;background:var(--bg);
color:var(--ink);border:1px solid var(--line);border-radius:8px;resize:vertical}
.review-actions{margin-top:12px}
.review-later{margin-left:auto}
.review-actions button{margin:0;font:inherit;min-height:40px;padding:6px 14px;border:1px solid var(--ink-3);border-radius:8px;
background:var(--card);color:var(--ink)}.review-actions .primary{background:var(--accent);color:#fff;border-color:var(--accent);font-weight:600}
'''

WAITING_REASON_START = '<span class="review-waiting-why">Waiting reason: '
WAITING_REASON_END = '</span>'
WAITING_REASON_STYLE = '.review-waiting-why{display:block;color:var(--ink-3);font-size:.85em}'


def waiting_reason_html(reason: str) -> str:
    return WAITING_REASON_START + pasted_image.render_joined_words(reason, html.escape) + WAITING_REASON_END if reason else ''


STYLE = '<style>' + QUESTION_COLOR_RULE + SUBMISSION_EVIDENCE_STYLE + REVIEW_FORM_STYLE + item_links.NUMBER_STYLE + WAITING_REASON_STYLE + '''
main:has(>[data-review]){max-width:1124px}
[data-review]{display:flex;flex-wrap:wrap;align-items:center}
[data-review]>:is(.page-title,.page-heading,.review-queue){flex:0 0 100%;min-width:0}
[data-review]>.page-top{margin-bottom:4px}
[data-review]>.page-top>.page-status{margin:0;min-width:0}
[data-review]>.page-top>.record-filter-words{margin:0}
.review-title{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
[data-review] .record-filter-row{margin-bottom:12px}
[data-review] .list-filters:has(>[data-clear-linked-reviews][hidden]){display:none}
[data-review] .record-filter-row>div{gap:8px}
[data-clear-linked-reviews]{display:inline-flex;align-items:center;gap:6px;font:inherit;font-size:14px;min-height:36px;
background:var(--card);border:1px solid var(--line);border-radius:999px;color:var(--ink-2);padding:5px 14px;margin:0}
[data-clear-linked-reviews][aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#fff}
.review-icon{display:inline-flex;vertical-align:middle;margin-right:5px}.review-icon svg{width:18px;height:18px}
.change{--type-color:#62b7ef}.investigation{--type-color:#30c1ad}
.proposal{--type-color:#f27ab8}.efficiency{--type-color:#a3d63a}.bug{--type-color:#ed876b}.response{--type-color:#edc46d}
.review-icon{color:var(--type-color)}.review-panel{border-left-color:var(--type-color);grid-template-columns:1.25fr 1fr;padding:0 20px 18px 58px;gap:4px 28px}
.response-answer time{display:block;margin-bottom:8px;color:var(--ink-3);font-size:12px}
.review-log-column{display:flex;flex-direction:column;min-width:0}.review-log-column>.list-log-panel{flex:1 0 0}
.review-log-column>.list-log-panel:not(:last-child){min-height:8rem}
.review-panel [data-review-form]{grid-column:1/-1;border-top:1px solid var(--line);padding-top:12px;margin-top:10px}
[data-review-form] label{display:block;font-weight:600;margin-bottom:6px}
[data-review-form] textarea,[data-review-draft]{display:block;box-sizing:border-box;width:100%;font:inherit;padding:9px 12px;background:var(--bg);
color:var(--ink);border:1px solid var(--line);border-radius:8px;resize:vertical}
.question-choices label:has(input:disabled){opacity:.45;cursor:default}
.review-actions{margin-top:12px}
.review-later{margin-left:auto}
.list-table small[data-new-answer]{color:var(--accent)}
.list-log span{white-space:pre-wrap}
.review-source{grid-column:1/-1;color:var(--ink-3);font-size:12px;margin-top:16px!important}
.list-table .list-row td:last-child{text-align:right}.list-table [data-detail]>td{text-align:left}
.review-handoff{display:block;margin-top:4px;color:var(--ink-2)}
.review-handoff>:is(span,time){white-space:nowrap}
.review-handoff>.staff-name{display:inline-block;min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}
@media(min-width:961px){.review-handoff{display:flex;align-items:baseline;gap:.25em}}
@media(max-width:960px){[data-review] .list-row td:last-child::before{content:'Age: '}
.review-panel{grid-template-columns:1fr;padding:0 14px 16px}.review-log-column{display:block}}
@media(width>800px){
 [data-review]>.page-top{display:grid;grid-template-columns:minmax(0,1fr) 300px;align-items:center;column-gap:16px}
 [data-review]>.page-top>:is(.page-title,.page-heading,[data-page-actions]){grid-column:1/-1}
}
@media(max-width:800px){
 [data-review]>.page-top>.record-filter-words{width:100%;margin-top:8px}
}
@media(max-width:640px){
 [data-review]>.page-top>.record-filter-words{flex:0 0 100%}
 .review-queue{margin-top:12px}
}
@media(max-width:480px){[data-review] .record-filter-row{grid-template-columns:minmax(0,1fr)}}
</style>'''

CARD_VIEW_STYLE = '''<style>
:root:has([data-review-card]){overflow:hidden;scrollbar-gutter:auto}
:root:has([data-studio-report]){overflow:auto}
:root[data-send-undo-space]:has([data-review-card]){padding-bottom:0;scroll-padding-bottom:auto}
:root:not(.layout-measuring) main:has(>[data-review-card]){max-width:none;padding:0}
.review-box{position:relative;box-sizing:border-box;display:flex;flex-direction:column;max-height:calc(100dvh - var(--send-undo-space,0px));padding:24px;background:var(--card)}
.review-box-header{flex:none}
.review-box-header h1{margin:0 0 8px;padding-right:84px;font-size:24px;white-space:pre-line;overflow-wrap:anywhere}
.review-box.list-table{padding:0;border:0;border-radius:0;background:var(--hover)}
.review-box.list-table .review-box-footer{margin:0;padding:12px 20px 16px;box-shadow:inset 3px 0 0 var(--accent)}
.review-box.list-table tbody{margin:0;overflow:visible;border:0}
.review-box.list-table .review-title{white-space:pre-line}
.review-box.list-table:not([data-whole-scroll]) .list-row.open{position:sticky;top:0;z-index:1;background:var(--hover)}
.review-box.list-table .review-source{padding-bottom:16px}
@media(max-width:960px){.review-box.list-table .list-row td:last-child::before{content:'Age: '}}
.review-box-meta{display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px;color:var(--ink-3);font-size:13px}
.review-box-scroll{min-height:var(--review-body-min,0px);overflow:auto;scrollbar-gutter:stable}
:is(.review-box,.review-box-scroll){scrollbar-width:thin;
scrollbar-color:color-mix(in srgb,var(--ink-3) 45%,var(--card)) transparent}
.review-box[data-whole-scroll]{overflow:auto}
.review-box[data-whole-scroll] .review-box-scroll{flex:none;overflow:visible}
.review-box .review-panel{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);
column-gap:24px;row-gap:0;border:0;padding:0}
.review-box .review-panel>div{min-width:0}
.review-box :is([data-title-fallback],[data-empty-review-section],.list-log-panel:has(.list-log:empty)){display:none}
/* The box scrolls as one area, so its log takes its full height. */
.review-box .review-log-column>.list-log-panel{flex:none;contain:none;min-height:0}.review-box .list-log-scroll{max-height:none;overflow:visible}
.review-box .review-panel:not(:has(.review-handoff,[data-review-body]>:not([data-empty-review-section])))
>div:nth-child(2){grid-column:1/-1}
.review-box .review-source{margin:12px 0 0!important}
.review-box-footer{position:relative;flex:none;margin-top:16px;padding-top:12px;border-top:1px solid var(--line)}
.review-box-footer form{margin:0}
.review-box-footer textarea{margin:0;max-height:9rem}
.review-box .later-menu{position:static}
.review-box [data-later-menu]{bottom:calc(100% + 6px)}
@media(max-width:799px){.review-box .review-panel{grid-template-columns:minmax(0,1fr)}}
@media(max-width:560px){
.review-box .review-actions{flex-direction:row;flex-wrap:wrap;gap:8px}
.review-box .review-action-group>div>button{font-size:14px;min-height:36px;padding-inline:10px}
.review-box-footer textarea{max-height:4rem}
}
.review-box [data-review-card-updates]{padding-inline:0}
[data-review-card-notice]{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
</style>'''

REVIEW_SAVE_REPORTS_SCRIPT = r'''
const reviewSaveFailurePath=''' + json.dumps(SAVE_FAILURE_PATH) + r''';
const reviewWordsUnsent='Saved. Your words are still unsent.';
const reviewReplyDeliveryFailure=result=>typeof result?.send_failure==='string' ? result.send_failure : '';
const reviewReceiptSavedWords=result=>result.outcome==='saved' && result.words_saved===true && !reviewReplyDeliveryFailure(result);
const reviewUnreadableSave=''' + json.dumps(page_frame.UNREADABLE_SAVE) + r''';
const reviewUnconfirmedSave=''' + json.dumps(page_frame.UNCONFIRMED_SAVE) + r''';
// A page can add words after the reason.
const reviewUnprovedReason=text=>text.startsWith(reviewUnconfirmedSave);
const newSaveAttempt=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),
 byte=>byte.toString(16).padStart(2,'0')).join('');
function createReviewSaveReports(drafts,requestSignal,changed){
 const pending=drafts.pendingSaveReports ??= new Map();
 function removeReport(attempt){
  clearTimeout(pending.get(attempt)?.retryTimer);
  pending.delete(attempt);
 }
 function add(attempt,report){
  removeReport(attempt);
  const queued={...report,checking:false,retryDelay:2000};
  pending.set(attempt,queued);
  void checkReport(attempt,queued);
 }
 function presentOutcome(key,draft,result){
  if(reviewReceiptSavedWords(result)){
   draft.notice?.remove();
   drafts.delete(key);
  }else{
   const message=draft.notice?.querySelector('p');
   if(message){message.textContent=draft.message;message.hidden=!draft.message;}
  }
  changed(key,draft,result);
 }
 async function checkReport(attempt,report){
  if(report.checking || pending.get(attempt)!==report) return;
  clearTimeout(report.retryTimer);
  report.checking=true;
  try{
   let response;
   try{
    const key=report.body.get('row');
    response=await heldFetch(reviewSaveFailurePath,{method:'POST',body:report.body,signal:requestSignal(),
     allowUndo:false,itemName:drafts.get(key)?.title || key,buttonName:report.body.get('outcome') || 'Retry'});
   }
   catch{return;}
   if(pending.get(attempt)!==report) return;
   if(response.status===400 || response.status===403){
    removeReport(attempt);
    return;
   }
   if(!response.ok) return;
   const result=await response.json().catch(()=>null);
   if(pending.get(attempt)!==report || !['saved','refused','missing','undone'].includes(result?.outcome)) return;
   if(result.studio_url && !report.linkShown){
    showMovedItem(result);
    report.linkShown=true;
   }
   const alertPending=result.alert_pending===true;
   if(!alertPending) removeReport(attempt);
   const foundSaved=result.outcome==='saved' && typeof result.words_saved==='boolean' && !reviewReplyDeliveryFailure(result);
   if(foundSaved){
    report.foundSaved?.(result);
    delete report.foundSaved;
   }
   if(report.confirmItemWords){
    if(foundSaved) report.confirmItemWords();
    return;
   }
   const key=report.body.get('row'),draft=drafts.get(key);
   if(draft?.failureAttempt!==attempt || draft.edit!==report.edit) return;
   // The report can hold other words than the box, for example after Retry. Only equal words leave the box.
   const boxWords=draft.edit.draft.feedback;
   if(result.words_saved===true && boxWords && boxWords!==report.body.get('feedback')) result.words_saved=false;
   if(!reviewReceiptSavedWords(result)){
    if(report.outcomeUnknown && typeof result.reason==='string') draft.message=result.reason;
    if(result.outcome==='undone') draft.message='This send was undone.';
    if(result.outcome==='saved'){
     const failure=reviewReplyDeliveryFailure(result);
     draft.message=failure || reviewWordsUnsent;
     if(!alertPending) delete draft.failureAttempt;
    }
   }
   presentOutcome(key,draft,result);
  }finally{
   report.checking=false;
   if(pending.get(attempt)===report){
    report.retryTimer=setTimeout(()=>void checkReport(attempt,report),report.retryDelay);
    report.retryDelay=Math.min(report.retryDelay*2,16000);
   }
  }
 }
 const flush=()=>Promise.all([...pending].map(([attempt,report])=>checkReport(attempt,report)));
 return {flush,add,get active(){return [...pending.values()].some(report=>report.checking);}};
}
'''

REVIEW_CARD_BODY_SCRIPT = r'''
const escapeText=value=>String(value).replace(/[&<>"']/g,letter=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[letter]));
const colored=(name,markup)=>markup || escapeText(name);
// The Age column sorts by age, so its down arrow puts the largest age first.
// A record with no filed time sorts as the oldest, as before.
const ageSortValue=filed=>filed ? -filed : 0;
const reviewShownState=entry=>entry.answering ? 'Answering' : entry.state;
const entrySortValues=entry=>[entry.id,entry.type,entry.ownerName,entry.title,reviewShownState(entry),ageSortValue(entry.filed)];
const detailId=key=>'review-detail-'+encodeURIComponent(key);
function reviewAge(since,full=false){
 const minutes=Math.max(0,Math.floor((Date.now()-since)/60000));
 if(minutes>=1440) return Math.floor(minutes/1440)+' d';
 if(minutes>=60) return Math.floor(minutes/60)+' h'+(full && minutes%60 ? ' '+minutes%60+' m' : '');
 return minutes+' min';
}
function updateHandoffAges(root=document){
 for(const stamp of root.querySelectorAll('[data-validating-age]')){
  const label=reviewAge(Date.parse(stamp.dateTime),true);
  if(stamp.textContent!==label) stamp.textContent=label;
 }
}
const reviewUrgency=entry=>({user:'Important',blocks:'Blocks work',soon:'Due soon',later:'Later'})[entry.urgency] || '';
const newAnswerMarkup=''' + json.dumps(question_path.NEW_ANSWER_HTML) + r''';
const reviewWaiting=entry=>entry.state==='Waiting' && entry.waitingWhy
 ? ''' + json.dumps(WAITING_REASON_START) + r'''+escapeText(entry.waitingWhy)
  +''' + json.dumps(WAITING_REASON_END) + r''' : '';
function reviewCardSummary(entry,titleLimit,icon){
 const node=document.createElement('tbody'),panel=detailId(entry.key);
 node.tabIndex=-1;
 Object.assign(node.dataset,{listItem:'',key:entry.key,cardId:entry.id,number:entry.id.toLowerCase(),title:entry.title.toLowerCase(),
  listItemFocus:entry.key,
  owner:entry.owner,sourceOwner:entry.sourceOwner,sourceName:entry.sourceName,state:entry.state,type:entry.type,
  order:entry.order,updated:entry.updated,unreadAnswer:entry.unreadAnswer,parked:'false',
  sortValues:JSON.stringify(entrySortValues(entry))});
 const short=titleLimit===null ? entry.title : entry.title.split(/\r?\n/)[0].slice(0,titleLimit);
 const stamp=entry.filed ? reviewAge(entry.filed*1000) : '';
 const typeLabel=entry.type[0].toUpperCase()+entry.type.slice(1);
 const stateLabel=reviewShownState(entry);
 const validating=entry.state==='Validating' && entry.type==='change';
 const handoff=entry.handoff?.[0];
 const age=handoff ? ' · Validating for <time data-validating-age datetime="'+escapeText(handoff)+'">'
  +reviewAge(Date.parse(handoff),true)+'</time>' : '';
 const handoffLine=validating && entry.owner ? '<span class="review-handoff">With '+colored(entry.ownerName,entry.ownerHtml)+age+'</span>' : '';
 const urgency=reviewUrgency(entry);
 const cells=['<button type="button" class="list-toggle" aria-expanded="false" aria-controls="'+panel+'">'
  +'<span class="list-chevron" aria-hidden="true">›</span>'+escapeText(entry.id)+'</button>',
  icon+typeLabel,colored(entry.ownerName,entry.ownerHtml)
  +(entry.sourceName!==entry.ownerName ? '<small>· '+colored(entry.sourceName,entry.sourceHtml)+'</small>' : ''),
  '<strong class="review-title" title="'+escapeText(entry.title)+'">'+escapeText(short===entry.title ? short : short+'…')+'</strong>'+handoffLine+reviewWaiting(entry)+(entry.unreadAnswer ? newAnswerMarkup : '')+(urgency ? '<small>'+escapeText(urgency)+'</small>' : ''),
  '<span class="list-state '+(stateLabel==='Open' ? 'warning' : 'muted')+'">'+stateLabel+'</span>',stamp];
 node.innerHTML='<tr class="list-row">'+cells.map((cell,at)=>'<td'+(at===0 ? ' class="record-id"' : '')+' data-label="'+['Id','Type','Owner','Item','State','Age'][at]+'">'+cell+'</td>').join('')
  +'</tr><tr data-detail id="'+panel+'" hidden><td colspan="6"><p data-record-loading role="status">Loading the item…</p></td></tr>';
 return node;
}
const plainReviewText=text=>text.replace(/\s+/g,' ').trim();
function reviewBodyText(element,omitHeading=false){
 const body=element.cloneNode(true);
 if(omitHeading) body.querySelector(':scope > h3')?.remove();
 body.querySelectorAll('[data-title-fallback],[data-title-ignore],.list-log,form,button,input,select,textarea,label,script,style')
  .forEach(node=>node.remove());
 const blocks=new Set('ADDRESS ARTICLE ASIDE BLOCKQUOTE BR DD DETAILS DIALOG DIV DL DT FIELDSET FIGCAPTION FIGURE FOOTER H1 H2 H3 H4 H5 H6 HEADER HGROUP HR LI MAIN MENU NAV OL P PRE SECTION SUMMARY TABLE TBODY TD TFOOT TH THEAD TR UL'.split(' '));
 const bodyText=node=>{
  if(node.nodeType===Node.TEXT_NODE) return node.textContent;
  const text=[...node.childNodes].map(bodyText).join('');
  return blocks.has(node.nodeName) ? ' '+text+' ' : text;
 };
 return plainReviewText(bodyText(body));
}
function updateTitleFallback(panel){
 const fallback=panel.querySelector('[data-title-fallback]');
 if(!fallback) return;
 fallback.hidden=reviewBodyText(panel.querySelector('[data-review-body]'))
  .includes(plainReviewText(fallback.querySelector('p').textContent));
}
function installReviewBody(row,body){
 row.dataset.bodyLoaded='true';
 const detail=recordDetails(row);
 if(typeof body==='string') detail.innerHTML=body;
 else detail.replaceChildren(body);
 const panel=detail.querySelector('.review-panel');
 if(panel) updateTitleFallback(panel);
 updateHandoffAges(detail);
}
'''

REVIEW_FORM_SCRIPT = REVIEW_SAVE_REPORTS_SCRIPT + r'''
const reviewDrafts=window.frameElement?.linkedReviewDrafts ?? new Map();
const reviewFormScope=form=>form.closest('[data-studio-question-card],[data-studio-change]') ?? recordDetails(recordFromDetail(form)) ?? form;
// A form that left its row still takes the path of a picture, so it keeps the key of its draft.
const reviewFormKeys=new WeakMap();
const reviewFormKey=form=>form.elements.studio_item?.value ? form.elements.row.value :
 form.closest('[data-studio-question-card]')?.dataset.studioQuestionCard ?? recordFromDetail(form)?.dataset.key ?? reviewFormKeys.get(form);
const reviewFormEdits=new WeakMap();
let presentReviewDraftCopy=update=>update(),reviewDraftsChanged=()=>{};
let presentReviewSaveOutcome=()=>{};
// Match Python str.strip() when the server checks for words.
const blankReviewWords=/^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/;
function reviewActionData(form,outcome,until,button){
 const data=new URLSearchParams(new FormData(form));data.set('outcome',outcome);
 if(button) data.set('button',reviewActionLabel(button));
 if(outcome==='answer' && button?.hasAttribute('data-refusal-answer')){
  data.set('feedback',button.dataset.refusalAnswer);
 }else if(outcome==='answer' && blankReviewWords.test(data.get('feedback') ?? '')){
  const choice=reviewFormScope(form).querySelector('input[name=choice]:checked');
  if(choice){
   form.elements.feedback.value=choice.value;
   data.set('feedback',choice.value);
  }
 }
 if(outcome==='later') data.set('later',until);
 if(outcome!=='approve') data.delete('assignee');
 return data;
}
function reviewActionLabel(button){
 return (button.querySelector('span') ?? button).textContent.trim();
}
function bindReviewForm(form,{zone,settings,send}){
 const remember=event=>rememberReviewDraft(form,event?.detail?.edited!==false);
 const words=form.elements.feedback,later=form.elements.later,assignee=form.elements.assignee;
 const row=recordFromDetail(form);
 reviewFormKeys.set(form,reviewFormKey(form));
 const stored=reviewDrafts.get(reviewFormKey(form));
 const showFeedbackRetry=data=>{
  let button=form.querySelector('[data-review-feedback-retry]');
  if(!button){
   button=document.createElement('button');
   button.type='button';
   button.dataset.reviewFeedbackRetry='';
   button.textContent='Retry';
   form.append(button);
  }
  const retry=new URLSearchParams(data);
  retry.set('feedback_retry','1');
  button.onclick=()=>void send(retry.get('outcome'),retry,'Retry');
 };
 form.showFeedbackRetry=showFeedbackRetry;
 if(stored?.feedbackRetry) showFeedbackRetry(stored.feedbackRetry);
 if(stored) restoreReviewDraft(form,stored.edit.draft);
 reviewFormEdits.set(form,stored?.edit);
 const choices=reviewFormScope(form).querySelectorAll('input[name=choice]');
 const submit=(outcome,until,button)=>send(outcome,reviewActionData(form,outcome,until,button),reviewActionLabel(button),button);
 const routedButtons=form.querySelectorAll('[data-send-assignee],button:has([data-send-with-words])');
 const requiredWords=form.querySelectorAll('button:is([value="question"],[value="feedback"],[value="answer"]:not([data-refusal-answer]))');
 const syncSendLabels=()=>{
  routedButtons.forEach(updateSendLabel);
  for(const button of requiredWords){
   const choice=button.value==='answer' && [...choices].some(input=>input.checked);
   button.disabled=Boolean(form.dataset.sending) || (!choice && blankReviewWords.test(words.value));
  }
 };
 form.syncSendLabels=syncSendLabels;
 const update=()=>{remember();syncSendLabels();};
 syncSendLabels();
 const ask=form.querySelector('[data-refusal-ask]'),editor=form.querySelector('[data-refusal-editor]');
 ask?.addEventListener('click',()=>{
  editor.hidden=!editor.hidden;
  ask.setAttribute('aria-expanded',String(!editor.hidden));
  if(!editor.hidden) words.focus();
 });
 choices.forEach(choice=>choice.addEventListener('change',()=>{words.value=choice.value;update();words.focus();}));
 later?.addEventListener('input',event=>{if(event.detail?.edited!==false) editedReviewLater.add(form);});
 [words,later,assignee].filter(Boolean).forEach(field=>{
  field.addEventListener('input',update);field.addEventListener('change',update);
 });
 // A refusal can return words to the draft while the form is not on the page.
 words.addEventListener('read-draft',()=>showWords(words,reviewDraftWords(reviewFormKey(form))));
 form.addEventListener('submit',event=>{
  event.preventDefault();
  const button=event.submitter;
  if(!button || button.disabled) return;
  const outcome=button.value;
  if(outcome==='later' || button.dataset.laterPreset){
   const until=parkRequestTime(form,button,zone(),settings(),later.value);
   if(until) void submit('later',until,button);
   return;
  }
  void submit(outcome,undefined,button);
 });
 if(later) bindDateTimePicker(form,{zone,settings,summaryPrefix:'Hides until '});
 return send;
}
// The Later picker writes its default time when it opens. Only a time that the user sets is part of a draft.
const editedReviewLater=new WeakSet();
function readReviewDraft(form){
 if(!form?.elements.feedback) return null;
 const choices=[...reviewFormScope(form).querySelectorAll('input[name=choice]')];
 const assignee=form.elements.assignee?.selectedOptions[0];
 const feedback=form.elements.feedback.value;
 return {feedback:blankReviewWords.test(feedback) ? '' : feedback,later:editedReviewLater.has(form) ? form.elements.later.value : '',
  assignee:assignee?.value ?? '',assigneeName:assignee?.dataset.assigneeName ?? assignee?.textContent ?? '',
  choice:choices.find(choice=>choice.checked)?.value || ''};
}
function rememberReviewDraft(form,edited=false){
 const draft=readReviewDraft(form);
 if(!draft) return;
 const row=recordFromDetail(form),key=reviewFormKey(form),cardId=row?.dataset.cardId;
 const stored=reviewDrafts.get(key);
 const previous=stored?.edit;
 if(form.elements.feedback.type!=='textarea' || (!edited && reviewFormEdits.get(form)!==previous))
  return previous;
 // A row can lose its selected radio button during a fade.
 draft.choice=draft.choice || previous?.draft.choice || '';
 if(!edited && previous && Object.keys(draft).every(field=>draft[field]===previous.draft[field])) return previous;
 if(!previous && !draft.feedback && !draft.later && !draft.choice && !draft.assignee) return;
 // A form that left its row still saves the path of a picture, so the draft keeps its item.
 const edit={draft,itemKey:window.frameElement?.studioItemKey ?? row?.dataset.key ?? reviewFormEdits.get(form)?.itemKey};
 const record=stored ?? {cardId:cardId || key,title:row?.querySelector('.review-title')?.title,message:'',notice:null};
 if(previous?.draft.feedback!==draft.feedback){
  record.message='';
  delete record.failureAttempt;
  if(!draft.feedback) delete record.previousBody;
 }
 record.edit=edit;
 reviewDrafts.set(key,record);
 reviewFormEdits.set(form,edit);
 drawReviewDraftNotice(record);
 reviewDraftsChanged();
 return edit;
}
function clearReviewDraft(key){
 hideReviewDraftNotice(key);
 reviewDrafts.delete(key);
 reviewDraftsChanged();
}
function confirmReviewDraft(key,submitted,words,form){
 const stored=reviewDrafts.get(key);
 if(stored && (stored.edit!==submitted || stored.edit.draft.feedback!==words)){
  if(stored.edit.draft.feedback) setReviewDraftMessage(key,stored.edit===submitted
   ? reviewWordsUnsent : 'Saved. Your newer words are unsent.');
  return;
 }
 clearReviewDraft(key);
 if(form?.elements.feedback){
  form.elements.feedback.value='';
  reviewFormEdits.set(form,null);
 }
}
function reviewDraftWords(key){return reviewDrafts.get(key)?.edit.draft.feedback || '';}
// Words or a Later date keep a draft; release() and hasDraft() use the same test.
function reviewDraftHeld(key){
 const draft=reviewDrafts.get(key)?.edit.draft;
 return Boolean(draft?.feedback || draft?.later);
}
function restoreReviewDraft(form,draft){
 if(form.elements.feedback.type==='textarea') form.elements.feedback.value=draft.feedback;
 if(form.elements.later){
  form.elements.later.value=draft.later;
  if(draft.later) editedReviewLater.add(form);
 }
 const assignee=form.elements.assignee;
 if(assignee){
  if(draft.assignee && ![...assignee.options].some(option=>option.value===draft.assignee)){
   const unavailable=new Option((draft.assigneeName || draft.assignee)+' — not available',draft.assignee);
   unavailable.dataset.assigneeName=draft.assigneeName || '';
   assignee.add(unavailable);
  }
  assignee.value=draft.assignee;
 }
 reviewFormScope(form).querySelectorAll('input[name=choice]').forEach(choice=>choice.checked=choice.value===draft.choice);
}
function drawReviewDraftNotice(record,anchor){
 const copy=record?.notice;
 if(!copy) return;
 showActionFailure(copy.querySelector('p'),reviewDraftMessage(record));
 presentReviewDraftCopy(()=>{
  if(record.notice!==copy) return;
  const words=record.edit.draft.feedback;
  copy.hidden=!words;
  const field=copy.querySelector('textarea');
  if(field.value!==words) field.value=words;
  if(anchor?.isConnected && copy.previousElementSibling!==anchor) anchor.after(copy);
 });
}
function reviewDraftMessage(record){return record.message || 'Your words are unsent.';}
function setReviewDraftMessage(key,message){
 const record=reviewDrafts.get(key);
 if(!record) return;
 record.message=message;
 drawReviewDraftNotice(record);
 reviewDraftsChanged();
}
function hideReviewDraftNotice(key){
 const record=reviewDrafts.get(key);
 if(!record?.notice) return;
 const copy=record.notice;
 record.notice=null;
 presentReviewDraftCopy(()=>copy.remove());
}
function showReviewDraftNotice(key,anchor){
 if(!reviewDraftWords(key)) return;
 const record=reviewDrafts.get(key),doc=anchor.ownerDocument;
 if(!record.notice){
  const copy=doc.createElement('section');
  copy.dataset.unsavedReviewKey=key;
  const status=doc.createElement('p');
  status.className='action-failure';
  status.setAttribute('role','status');
  const label=doc.createElement('label'),words=doc.createElement('textarea');
  label.textContent='Your words';
  words.readOnly=true;words.dataset.reviewDraft='';
  label.append(words);copy.append(status,label);
  record.notice=copy;
 }
 drawReviewDraftNotice(record,anchor);
}
async function recoverReviewRevision(reason,{form,notice,reload,current=()=>true,present=apply=>apply(),report,missing}){
 const revision=form.elements.revision?.value,key=recordFromDetail(form).dataset.key;
 const message=reason;
 const notify=text=>{
  if(report) report(text);
  else{
   setReviewDraftMessage(key,text);
   showActionFailure(notice,text);
  }
 };
 notify(message);
 const refreshError=error=>{
  if(current()) notify(message+' The card could not refresh. '+error.message);
 };
 try{
  const next=await reload();
  if(!current()) return;
  if(revision && next.revision===revision) throw new Error('The current revision is not available yet.');
  const apply=async()=>{
   const row=await next.show();
   if(!current()) return;
   const fresh=recordDetails(row)?.querySelector('[data-review-form]')
    ?? row?.querySelector('.review-box-footer [data-review-form]');
   if(fresh?.elements.feedback){
    if(!report) showActionFailure(fresh.querySelector('[data-send-status]'),message);
   }else missing?.();
  };
  await present(()=>apply().catch(refreshError));
 }catch(error){
  refreshError(error);
 }
}
function confirmedReviewWords(data,result){
 return result.words_saved===true ? data.get('feedback') : '';
}
const reviewSaveAttemptHeader=''' + json.dumps(SAVE_ATTEMPT_HEADER) + r''';
const reviewHeldUndone=''' + json.dumps(send_hold.HoldState.UNDONE.value) + r''';
const reviewHeldMissing=''' + json.dumps(send_hold.HoldState.MISSING.value) + r''';
function reviewRequestSeconds(){
 const page=document.querySelector('[data-review], [data-list]');
 const cardSettings=document.querySelector('[data-card-settings]');
 return cardSettings ? JSON.parse(cardSettings.textContent).requestTimeoutSeconds :
  Number(page?.dataset.requestTimeoutSeconds) || 10;
}
''' + pasted_image.WORDS_SCRIPT + page_frame.SENT_WORDS_SCRIPT + r'''
function returnReviewWords(map,key,sent,message){
 const record=map.get(key) ?? {};
 const draft=record.edit?.draft;
 const feedback=appendWords(draft?.feedback,sent.draft.feedback);
 const later=draft?.later || sent.draft.later;
 record.edit={itemKey:sent.itemKey,draft:{...sent.draft,...draft,feedback,later}};
 record.message=message;
 map.set(key,record);
 return record;
}
function showReturnedReview(form,record){
 restoreReviewDraft(form,record.edit.draft);
 reviewFormEdits.set(form,record.edit);
 form.syncSendLabels();
 const status=reviewFormScope(form).querySelector('[data-send-status]');
 if(status) showActionFailure(status,record.message);
}
const reviewRequestSignal=()=>AbortSignal.timeout(reviewRequestSeconds()*1000);
function reviewSaveOutcomeChanged(key,draft,result){
 const form=[...document.querySelectorAll('[data-review-form]')].find(item=>reviewFormEdits.get(item)===draft.edit);
 if(form){
  setCardSubmitting(form,false);
  if(reviewReceiptSavedWords(result)){
   form.elements.feedback.value='';
   reviewFormEdits.delete(form);
  }
  form.syncSendLabels?.();
 }
 presentReviewSaveOutcome(key,draft,result);
 reviewDraftsChanged();
}
const reviewSaveReports=window.frameElement?.linkedReviewSaveReports ??
 createReviewSaveReports(reviewDrafts,reviewRequestSignal,reviewSaveOutcomeChanged);
const flushReviewSaveReports=reviewSaveReports.flush;
addEventListener('online',()=>void flushReviewSaveReports());
async function reviewFetch(url,options){
 const response=await readReviewPage(url,options,reviewRequestSignal);
 void flushReviewSaveReports();
 return response;
}
async function saveReviewAction(data,{
 form,hold,receiver,button,url=location.pathname,saveOnly=false,undoText,sending,confirmItemWords,itemDraft,confirmedSave,kept,saved,failed,
 unconfirmed=failed,deliveryFailed=failed,refused,undone=failed,displayFailed,recover,foundSaved,postFinished,finished
}){
 const key=data.get('row'),draft=confirmItemWords ? undefined : reviewDrafts.get(key),edit=draft?.edit;
 const retrying=data.has('feedback_retry'),action=data.get('outcome');
 const routes=JSON.parse(form.dataset.reviewRecipients || '{}');
 const carriesOptionalWords=(action==='later' || action==='decline' ||
  (action==='read' && form.dataset.reviewType!=='response')) && routes[action+'-with-words']?.length &&
  !blankReviewWords.test(data.get('feedback') ?? '');
 const offerFeedbackRetry=()=>{
  if(draft && reviewDrafts.get(key)===draft) draft.feedbackRetry=new URLSearchParams(data);
  form.showFeedbackRetry(data);
 };
 const attempt=newSaveAttempt();
 const seconds=reviewRequestSeconds();
 let conflict=false,confirmed=false,response,result;
 const noteFailure=(reason,outcomeUnknown,failedAttempt=attempt)=>{
  const body=new URLSearchParams({row:key,token:data.get('token'),feedback:data.get('feedback'),
   reason,failure_attempt:failedAttempt});
  if(draft && reviewDrafts.get(key)===draft && draft.edit===edit){
   draft.failureAttempt=failedAttempt;
   reviewDraftsChanged();
  }
  reviewSaveReports.add(failedAttempt,{body,edit,outcomeUnknown,confirmItemWords,foundSaved});
 };
 try{
  const later=action==='later';
  const shownReceiver=later ? undefined : button && sendReceiver(button);
  if(shownReceiver!==undefined) data.set('receiver',shownReceiver ?? '');
  const saveAction=saveOnly || action==='validate' || (later && !data.get('feedback').trim());
  const options={onStored:sending,method:'POST',body:data,headers:{[reviewSaveAttemptHeader]:attempt},allowUndo:!retrying,
   itemName:draft?.title || recordFromDetail(form)?.querySelector('.review-title')?.title || key,
   buttonName:retrying ? 'Retry' : button ? reviewActionLabel(button) : action,undoText,requestTimeoutSeconds:seconds,
   hasWords:Boolean(data.get('feedback')?.trim()) && !button?.hasAttribute('data-refusal-answer'),
   keepRefusal:Boolean(data.get('studio_item') || data.get('list_item'))};
  if(edit?.draft.feedback && edit.draft.feedback===data.get('feedback')){
   options.onRequestId=id=>{edit.requestId=id;reviewDraftsChanged();};
  }else if(itemDraft) options.onRequestId=itemDraft.sending;
  const pending=new Promise(resolve=>{
   if(form.dataset.reviewType==='response') options.onPending=reply=>{
    if(!reply.words_saved || !reply.detail_closed) return false;
    resolve(Response.json(reply));
    // Keep the outbox active until it receives the final reply.
    return false;
   };
  });
  try{
   response=await Promise.race([hold.post(url,options,saveAction ? null : shownReceiver ?? receiver),pending]);
  }finally{
   postFinished?.();
   if(edit?.requestId){delete edit.requestId;reviewDraftsChanged();}
   itemDraft?.returned();
  }
  void flushReviewSaveReports();
  conflict=response.status===409;
  result=await response.json().catch(()=>null);
  if(response.status===404 && result?.hold_state===reviewHeldUndone) throw new SendUndone();
  if(!response.ok){
   if(response.status===400) refused?.(result?.refusal);
   throw new Error(result?.reason || 'HTTP '+response.status);
  }
  if(result?.applied===false){
   hold.restore();
   confirmed=true;
   if(result.words_saved===true){
    if(confirmItemWords) confirmItemWords();
    else confirmReviewDraft(key,edit,confirmedReviewWords(data,result),form);
   }
   await kept?.(result);
   return;
  }
  const sendFailure=reviewReplyDeliveryFailure(result);
  if(sendFailure){
   hold.restore();
    if(result.action_feedback===true) offerFeedbackRetry();
   deliveryFailed(sendFailure);
    if(result.action_feedback!==true || typeof result.words_saved==='boolean')
     noteFailure(sendFailure,false);
   return;
  }
   if(result?.action_feedback===true && typeof result.words_saved!=='boolean') result.words_saved=true;
  if(typeof result?.answer!=='string' || typeof result.words_saved!=='boolean'){
   hold.restore();
    if(carriesOptionalWords) offerFeedbackRetry();
   unconfirmed(reviewUnconfirmedSave);
   noteFailure(reviewUnreadableSave,true);
   return;
  }
  confirmed=true;
  confirmItemWords?.();
  confirmedSave?.(result);
  showMovedItem(result);
   if(retrying){
    if(draft) delete draft.feedbackRetry;
    form.querySelector('[data-review-feedback-retry]')?.remove();
    if(reviewDraftWords(key) && reviewDraftWords(key)!==data.get('feedback')){
     form.dataset.reviewSavedDraft='';
     hold.restore();
     deliveryFailed('Sent the original words. Your new words are in the box.');
     return;
    }
   }
  await saved(result);
 }catch(error){
  const wasHeld=hold.restore();
  if(error instanceof SendUndone) await undone(error.message);
  else if(confirmed) displayFailed(wasHeld);
  else{
   const lostReply=!response || !result || (response.status===404 && result.hold_state===reviewHeldMissing) ||
    response.status===503;
   const refusedAttempt=typeof result?.failure_attempt==='string' ? result.failure_attempt : undefined;
   if(lostReply && !refusedAttempt){
    if(carriesOptionalWords) offerFeedbackRetry();
    unconfirmed(reviewUnconfirmedSave);
    noteFailure(error.message,true);
    return;
   }
   if(refusedAttempt) noteFailure(error.message,false,refusedAttempt);
   if(conflict) await recover(error.message);
   else await failed(error.message);
  }
 }finally{
  await finished(conflict,result);
 }
}
'''

REVIEW_CARD_SCRIPT = REVIEW_CARD_BODY_SCRIPT + REVIEW_FORM_SCRIPT

CARD_START_SCRIPT = r'''let startReviewCard;
document.addEventListener('DOMContentLoaded',()=>{
 const complete=hasDetailEnd(document.body.lastElementChild?.outerHTML ?? '');
 const card=document.querySelector('[data-review-card]') ?? document.querySelector('main') ?? document.body;
 card.insertAdjacentHTML('afterbegin','<div class="review-card-status" data-review-card-updates>'+
  '<span role="status" data-review-card-notice></span>'+
  '<button type="button" data-show-record-updates hidden>Show updates</button></div>');
 if(complete) startReviewCard?.();
 else showActionFailure(card.querySelector('[data-review-card-notice]'),'The card is unavailable.');
 window.frameElement?.dispatchEvent(new Event('review-card-parsed'));
},{once:true});
'''

CARD_VIEW_SCRIPT = r'''startReviewCard=()=>{
const frame=window.frameElement;
const card=document.querySelector('[data-review-card]'),updates=card.querySelector('[data-review-card-updates]');
const notice=updates.querySelector('[data-review-card-notice]'),showUpdates=updates.querySelector('[data-show-record-updates]');
const studioReport=card.hasAttribute('data-studio-report');
function report(text){
 setReviewDraftMessage(card.firstElementChild?.dataset.key,text);
 showActionFailure(notice,text);
 notice.title=text;
}
const motion=createCardMotion(()=>card);
const boxFrame=frame?.closest('[data-list-review-dialog]') ? frame : null;
function fitReviewBox(){
 const box=card.firstElementChild;
 const header=box.querySelector('.review-box-header'),footer=box.querySelector('.review-box-footer');
 const menu=footer?.querySelector('[data-later-menu]');
 const style=getComputedStyle(box),oldMin=box.style.getPropertyValue('--review-body-min');
 const summary=box.querySelector('.list-row.open')?.getBoundingClientRect().height ?? 0;
 const minBody=footer ? Math.max(summary+96,(menu?.offsetHeight || 0)+6) : 0;
 const fixedHeight=parseFloat(style.paddingTop)+(header?.getBoundingClientRect().height ?? 0)+parseFloat(style.paddingBottom)
  +(footer ? parseFloat(getComputedStyle(footer).marginTop)+footer.getBoundingClientRect().height : 0);
 const min=minBody+'px';
 box.style.setProperty('--review-body-min',min);
 if(boxFrame){
  const height=box.querySelector('table').getBoundingClientRect().height;
  boxFrame.style.setProperty('--review-card-height',Math.ceil(fixedHeight+Math.max(minBody,height))+'px');
 }
 const whole=fixedHeight+minBody>parseFloat(style.maxHeight);
 box.toggleAttribute('data-whole-scroll',whole);
 if(whole && min!==oldMin && menu?.contains(document.activeElement))
  document.activeElement.scrollIntoView({block:'nearest'});
}
const resizeBox=new ResizeObserver(fitReviewBox);
window.addEventListener('resize',fitReviewBox);
function showCard(row){
 if(boxFrame) row.querySelector('[data-record-inline-view]').prepend(updates);
 else row.querySelector('.review-box-header').append(updates);
 card.replaceChildren(row);
 resizeBox.disconnect();
 resizeBox.observe(row,{box:'border-box'});
 for(const element of row.querySelectorAll('table,.review-box-header,[data-review-detail],.review-box-footer,[data-later-menu]'))
  resizeBox.observe(element,{box:'border-box'});
 fitReviewBox();
}
async function readCard({keepDraft=false}={}){
 const response=await reviewFetch(location.href,{cache:'no-store',signal:reviewRequestSignal()});
 // A card with unsent words stays after its item leaves.
 if(keepDraft && response.status===404 && boxFrame?.reviewDraft?.hasDraft()) return null;
 if(!response.ok) throw new Error('HTTP '+response.status);
 const template=document.createElement('template');
 template.innerHTML=await readCompleteDetail(response,'The card is unavailable.');
 const page=template.content;
 const body=page.querySelector('[data-card-body]')?.content;
 if(!body) throw new Error('The card is unavailable.');
 const {cardFadeOutMs,cardFadeInMs}=page.querySelector('[data-review-card]').dataset;
 Object.assign(card.dataset,{cardFadeOutMs,cardFadeInMs});
 return {revision:body.querySelector('[name="revision"]')?.value,show:(animate=true)=>mountCard(page,animate)};
}
function mountCard(page,replaceCard=false){
 const {entry,titleText,zone,later:settings}=JSON.parse(page.querySelector('[data-card-settings]').textContent);
 const row=boxFrame ? linkedRecord(page,entry) : standaloneRecord(entry);
 installReviewBody(row,page.querySelector('[data-card-body]').innerHTML);
 if(boxFrame) recordDetails(row).querySelector('.list-panel')?.classList.add('list-panel-column');
 const title=plainReviewText(titleText);
 for(const section of row.querySelectorAll('[data-review-body] > section,[data-review-body] > .change-text > section')){
  if(!section.querySelector('a[href]') && reviewBodyText(section,true)===title) section.dataset.emptyReviewSection='';
 }
 const form=row.querySelector('[data-review-form]');
 if(!form?.elements.feedback) form?.remove();
 else{
  const footer=document.createElement('footer');
  footer.className='review-box-footer';footer.append(form);row.append(footer);
 }
 if(replaceCard){
  if(form?.elements.feedback) setCardSubmitting(form,true);
  return motion.switchCard(card.firstElementChild,row,()=>showCard(row)).then(()=>{
   if(form?.elements.feedback) setCardSubmitting(form,false);
   return bindCard(row,zone,settings);
  });
 }
 showCard(row);
 return bindCard(row,zone,settings);
}
function linkedRecord(page,entry){
 const template=page.querySelector('[data-record-overlay]').content;
 const box=template.firstElementChild.cloneNode(true);
 const item=reviewCardSummary(entry,null,template.querySelector('.review-icon').outerHTML);
 box.querySelector('table').append(item);
 openRecordOverlay(item,()=>boxFrame.closest('dialog').querySelector('[data-close]').click());
 Object.assign(box.dataset,{listItem:'',key:entry.key,type:entry.type,state:entry.state});
 box.openDetails=recordDetails(item);
 return box;
}
function standaloneRecord(entry){
 const row=document.createElement('article');
 row.className='review-box';
 Object.assign(row.dataset,{listItem:'',key:entry.key,state:entry.state,type:entry.type});
 const type=entry.type[0].toUpperCase()+entry.type.slice(1);
 const state=reviewShownState(entry),urgency=reviewUrgency(entry);
 row.innerHTML='<header class="review-box-header"><div class="review-box-meta">'
  +'<span>'+escapeText(entry.id)+'</span><span>'+type+'</span><span>'+colored(entry.ownerName,entry.ownerHtml)+'</span>'
  +'<span class="list-state '+(state==='Open' ? 'warning' : 'muted')+'">'+state+'</span>'
  +(entry.filed ? '<time datetime="'+new Date(entry.filed*1000).toISOString()+'">'+reviewAge(entry.filed*1000)+'</time>' : '')
  +reviewWaiting(entry)+(entry.unreadAnswer ? newAnswerMarkup : '')+(urgency ? '<span>'+escapeText(urgency)+'</span>' : '')+'</div></header>'
  +'<div class="review-box-scroll" role="region" aria-label="'+(studioReport ? 'Report details' : 'Review details')
  +'" tabindex="0"><div data-review-detail></div></div>';
 const header=row.querySelector('.review-box-header');
 const heading=document.createElement('h1');
 heading.textContent=entry.title;
 header.prepend(heading);
 row.openDetails=row.querySelector('[data-review-detail]');
 return row;
}
function bindCard(row,zone,settings){
 const form=row.querySelector('[data-review-form]'),key=row.dataset.key;
 const settled=(settledKey,draft,result)=>{
  if(settledKey!==key || reviewFormEdits.get(form)!==draft.edit) return;
  const wordsSaved=reviewReceiptSavedWords(result);
  if(wordsSaved){
   form.elements.feedback.value='';
   reviewFormEdits.delete(form);
  }
  setCardSubmitting(form,false);
  form.syncSendLabels?.();
  report(wordsSaved ? '' : draft.message);
 };
 presentReviewSaveOutcome=settled;
 const revealDraft=()=>{
  if(form?.elements.feedback?.type==='textarea') hideReviewDraftNotice(key);
  else showReviewDraftNotice(key,notice);
 };
 if(boxFrame) boxFrame.reviewDraft={
  reveal:revealDraft,
  returned:(id,record)=>{
   if(id===key){showReturnedReview(form,record);report(record.message);}
  },
  settled,
  hide:anchor=>{
   rememberReviewDraft(form);
   showReviewDraftNotice(key,anchor);
  },
  release:()=>{if(!reviewDraftHeld(key)) clearReviewDraft(key);},
  hasDraft:()=>{
   rememberReviewDraft(form);
   return reviewDraftHeld(key);
  },
 };
 revealDraft();
 showUpdates.onclick=null;
 if(!form?.elements.feedback) return row;
 form.querySelector('[data-send-status]')?.remove();
 let conflict='',applyUpdate;
 showUpdates.onclick=async()=>{
  if(!applyUpdate) return;
  const apply=applyUpdate;applyUpdate=null;
  const hadFocus=document.activeElement===showUpdates;
  showUpdates.disabled=true;
  await apply();
  showUpdates.disabled=false;
  if(form.isConnected){applyUpdate=apply;return;}
  const focus=document.activeElement;
  showUpdates.hidden=true;
  if(hadFocus && (focus===showUpdates || focus===document.body))
   card.querySelector('[name="feedback"]')?.focus({preventScroll:true});
 };
 const busy=active=>{
  setCardSubmitting(form,active);
  if(!active) form.syncSendLabels?.();
  if(form.hasAttribute('data-review-saved-draft'))
   form.querySelectorAll('button').forEach(button=>button.disabled=true);
  if(frame){
   frame.toggleAttribute('data-saving',active);
   frame.dispatchEvent(new Event('review-card-busy'));
  }
 };
 const recover=reason=>{
  conflict=reason;
  const present=apply=>{
   applyUpdate=apply;
   showUpdates.hidden=false;
   for(const button of form.querySelectorAll('button:is([type="submit"],:not([type]))'))
    button.setAttribute('aria-disabled','true');
  };
  return recoverReviewRevision(reason,{form,report,present,reload:readCard});
 };
 const send=async(outcome,data,_label,button)=>{
  if(cardSubmitBlocked(form) || form.hasAttribute('data-review-saved-draft') || !showUpdates.hidden) return;
  const submitted=rememberReviewDraft(form,true);
  busy(true);
  if(conflict){
   await recover(conflict);
   busy(false);
   return;
  }
  report('');
  let saved=false;
  const hold=holdCard(row,undefined,{undoPressed(){
   if(!boxFrame) return;
   answer?.undo();
   boxFrame.dispatchEvent(new Event('review-card-undo'));
   return ()=>{answer?.repeat();hideForSend();};
  }});
  const hideForSend=()=>{
   if(boxFrame) boxFrame.dispatchEvent(new Event('review-card-sending'));
   else hold.hide();
  };
  const answer=boxFrame?.startAnswerRead?.(data);
  const finishSave=(message='')=>{
   if(reviewDraftWords(key)){
    hold.restore();
    report(reviewDrafts.get(key).message);
    if(boxFrame){
     boxFrame.dataset.focusReviewDraft='';
     boxFrame.dispatchEvent(new Event('review-card-saved-with-draft'));
    }
    return;
   }
   saved=true;
   frame?.removeAttribute('data-saving');
   if(frame && !studioReport){
    frame.dispatchEvent(new CustomEvent('review-card-saved',{detail:message}));
   }else location.reload();
  };
  await saveReviewAction(data,{
   form,hold,url:card.dataset.actionPath || location.pathname,
   saveOnly:new URLSearchParams(location.search).get('view')==='studio-question',
   receiver:sendActionReceiver(form,data,button),button,
   sending:stored=>{if(stored) hideForSend();},
   confirmedSave:result=>{
    // The Studio can remove this window at the end of the save.
    answer?.finish(result,true);
    confirmReviewDraft(key,submitted,confirmedReviewWords(data,result),form);
   },
   kept:result=>{
    answer?.finish(result,result.words_saved===true);
    if(result.words_saved) finishSave();
   },
   saved:result=>{
    if(result.studio_url && !frame){saved=true;hold.restore();return;}
    finishSave(result.detail_unavailable ? 'Saved; the item could not refresh.' : '');
   },
   failed:report,
   // Show no reason while the page checks the outcome of the save.
   unconfirmed:()=>report(''),
   deliveryFailed:report,
   undone:message=>{
    report(message);
    if(boxFrame?.hidden) boxFrame.dataset.focusReviewDraft='';
    else form.elements.feedback.focus();
   },
   displayFailed:()=>finishSave('Saved; the item could not refresh.'),
   recover,
   finished:(_conflict,result)=>{
    answer?.finish(result,false);
    if(!saved) busy(false);
   }
  });
 };
 bindReviewForm(form,{zone:()=>zone,settings:()=>settings,send});
 if(reviewDrafts.get(key)?.message) report(reviewDrafts.get(key).message);
 return row;
}
mountCard(document);
if(boxFrame){
 let reading=false;
 const {typingQuietSeconds}=JSON.parse(document.querySelector('[data-card-settings]').textContent);
 const typingPause=pageTypingPause(typingQuietSeconds);
 const pickerObserver=new MutationObserver(()=>{
  if(dateTimePickerOpen(card)) return;
  pickerObserver.disconnect();
  void refreshCard();
 });
 const pickerBlocksRefresh=()=>{
  if(!dateTimePickerOpen(card)) return false;
  pickerObserver.observe(card,{subtree:true,attributes:true,attributeFilter:['hidden']});
  return true;
 };
 const refreshCard=async()=>{
  const form=card.querySelector('[data-review-form]');
  const revision=form?.elements.revision?.value;
  const current=()=>form.isConnected && !cardSubmitBlocked(form) && showUpdates.hidden && !pickerBlocksRefresh();
  if(reading || !revision || !current()) return;
  reading=true;
  try{
   const beforeRead=typingPause(current);
   if(beforeRead) await beforeRead;
   if(!current()) return;
   const fresh=await readCard({keepDraft:true});
   if(!fresh || fresh.revision===revision || !current()) return;
   const beforeApply=typingPause(current);
   if(beforeApply) await beforeApply;
   if(!current()) return;
   const field=form.elements.feedback;
   const focus=field===document.activeElement;
   const {selectionStart,selectionEnd,selectionDirection}=field;
   rememberReviewDraft(form);
   setCardSubmitting(form,true);
   const readOnly=field.readOnly;
   field.readOnly=true;
   try{await fresh.show(false);}
   finally{
    if(form.isConnected){setCardSubmitting(form,false);form.syncSendLabels?.();field.readOnly=readOnly;}
   }
   if(focus && document.activeElement===document.body){
    const next=card.querySelector('[name="feedback"]');
    if(next){
     next.focus({preventScroll:true});
     next.setSelectionRange(selectionStart,selectionEnd,selectionDirection);
    }
   }
  }catch(error){
   if(current()) report('The card could not refresh. '+error.message);
  }finally{reading=false;}
 };
 window.addEventListener('message',event=>{
  if(event.source===parent && event.origin===location.origin && event.data==='console-shown') void refreshCard();
 });
}
void flushReviewSaveReports();
setInterval(updateHandoffAges,5000);
};'''

RECORD_LINK_SCRIPT = r'''
const reviewRecordLinks={stableItemLinks:true,hasKey:key=>index.has(key),
 resolveItem:value=>resolveShownRecordId(index,value)};
'''

CARD_REQUEST_SCRIPT = record_table.SCRIPT + console.REVIEW_PLACE_SCRIPT + RECORD_LINK_SCRIPT + page_frame.DETAIL_END_SCRIPT + r'''
const kinds=''' + json.dumps(WIRE_TYPES) + ''',states=''' + json.dumps(INDEX_STATES) + r''';
function indexEntry(payload,row,at){
 const owner=payload.n[row[3]],source=payload.n[row[4]];
 return {key:row[0],id:row[1] || row[0],type:row[13]?'response':kinds[row[2]],owner:owner[0],sourceOwner:source[0],
  ownerName:owner[1],sourceName:source[1],title:row[5],state:states[row[6]],filed:row[7],updated:row[8],
   hiddenUntil:row[9],ownerHtml:owner[2],sourceHtml:source[2],urgency:row[10] || 'normal',handoff:row[11],
   waitingWhy:row[12],unreadAnswer:row[15]===true,answering:row[16]===true,
   answerFollowup:row[17]===true,order:at+row[6]*payload.r.length};
}
function readIndex(payload){
 return new Map(payload.r.map((row,at)=>[row[0],indexEntry(payload,row,at)]));
}
let index=readIndex(JSON.parse(document.querySelector('[data-review-index]').textContent));
function requestReviewCard(key,version,saved=false,fetchCard=reviewFetch){
 const query=new URLSearchParams({body:key,version});
 if(saved) query.set('saved','1');
 const timeout=Number(document.querySelector('[data-review]').dataset.requestTimeoutSeconds)*1000;
 return fetchCard(location.pathname+'?'+query,{cache:'no-store',signal:AbortSignal.timeout(timeout)})
  .then(async response=>({response,text:response.ok ? await readCompleteDetail(response,
   saved ? 'The saved item body is unavailable.' : 'The item body is unavailable.') : ''}));
}
const firstReviewCard=(()=>{
 const frame=window.frameElement;
 if(frame?.reviewPlace){
  const {place,table}=frame.reviewPlace;
  delete frame.reviewPlace;
  if(!history.state?.recordTable && place===location.pathname+location.search+location.hash)
   history.replaceState({recordTable:table},'');
 }
 const params=recordPlaceParams(reviewPlaceOptions);
 legacyReviewPlace(params);
 const {key,pending}=recordItemLink(params,reviewRecordLinks);
 if(pending || !index.has(key)) return null;
 const version=document.querySelector('[data-review]').dataset.version;
 // Start the linked card request before the save report handler is available.
 const result=requestReviewCard(key,version,false,(url,options)=>readReviewPage(url,options,
  ()=>AbortSignal.timeout(Number(document.querySelector('[data-review]').dataset.requestTimeoutSeconds)*1000)));
 void result.catch(()=>{});
 return {key,version,result};
})();
'''

REVIEW_QUEUE_SCRIPT = (question_path.queue_script() + '''
const reviewQueues=''' + json.dumps(review_items.QUEUE_BY_STATE) + ''';
const showsForQueue=''' + json.dumps({
    queue: 'open' if state == ReviewState.OPEN else state for state, queue in review_items.QUEUE_BY_STATE.items()
}) + ';\n')


SCRIPT = (page_frame.REFRESH_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT + record_table.DATE_TIME_SCRIPT
          + REVIEW_CARD_SCRIPT + r'''(reviewPlace => {
''' + REVIEW_QUEUE_SCRIPT + r'''
let content=document.querySelector('[data-review]');
const saved=new Map(),bodies=new Map(),bodyRequests=new Map();
const pendingSaves=new Map(),recovering=new Map();
const sentWords=[],retainedDrafts=new Set(),draftKey='review-drafts:'+location.pathname;
try{
 for(const [key,edit,entry,text] of JSON.parse(sessionStorage.getItem(draftKey) || '[]')){
  if(edit.requestId){sentWords.push([key,edit,entry,text]);continue;}
  reviewDrafts.set(key,{edit,title:entry.title,cardId:entry.id,message:''});
  if(text) reviewDrafts.get(key).previousBody={text,version:content.dataset.version};
  if(!index.has(key) && text){
   index.set(key,entry);
   bodies.set(key,{text,version:content.dataset.version});
   retainedDrafts.add(key);
  }
 }
}catch{}
const currentReviewSnapshot=snapshotOrder();
const scrollDepartures=new Set();
const savedVerdictsKey='review-saved-verdicts:'+location.pathname;
let focusAfterLoad=null,firstRequest=firstReviewCard;
let deferredLink=null,revealCreated=null,newItemRefresh;
let failedDelivery=null;
presentReviewSaveOutcome=(key,draft,result)=>{
 const retained=failedDelivery,row=view.openItem;
 if(row?.dataset.key===key && !pendingSaves.has(key)){
  const form=recordDetails(row)?.querySelector('[data-review-form]');
  drawSaveControls(form);
  if(form && draft.message && !reviewReceiptSavedWords(result))
   showActionFailure(form.querySelector('[data-send-status]'),draft.message);
 }
 if(reviewReceiptSavedWords(result) && result.detail_closed && row?.dataset.key===key){
  view.closeCard(key);
  void pageRefresh.refresh(true);
  return;
 }
 if(retained?.entry?.key!==key || retained.edit!==draft.edit) return;
 if(reviewReplyDeliveryFailure(result)){
  if(retained.session===view.openSession && row?.dataset.key===key)
   view.preserveRecordRowTop(()=>view.showActionResult(row,retained.submission,key,{kind:'failure',message:draft.message}));
 }else{
  failedDelivery=null;
  if(row?.dataset.key===key && !index.has(key)){view.closeCard(key);view.applyAction();}
 }
};
function missingDeliveryEntry(key){
 const entry=failedDelivery?.entry;
 return entry && entry.key===key && !index.has(key) &&
  failedDelivery.session===view.openSession && view.opened.has(key) ? entry : null;
}
function allEntries(){
 const entries=[...index.values()],missing=missingDeliveryEntry(failedDelivery?.entry.key);
 if(missing) entries.push(missing);
 return entries;
}
function rowOwners(entry){
 return entry.type==='bug' && entry.sourceOwner!==entry.owner ? [entry.owner,entry.sourceOwner] : [entry.owner];
}
function rowTypes(entry){
 if(entry.answering && entry.type==='question') return ['','response'];
 const types=entry.type==='bug' ? ['',entry.type,'investigations'] : ['',entry.type];
 if(entry.answering && entry.type!=='response') types.push('response');
 return types;
}
function reviewQueue(entry,now){
 return questionQueue(reviewQueues[entry.state],entry.unreadAnswer,entry.hiddenUntil>now,false,false);
}
function rowShows(entry){
 if(entry.answering && entry.answerFollowup) return ['open'];
 const queue=questionQueue(reviewQueues[entry.state],entry.unreadAnswer,false,false,false);
 return [showsForQueue[queue]];
}
const hasWaitingAnswers=()=>[...index.values()].some(entry=>entry.answering);
function availableForFilters(entry,{query,keys,now=Date.now()}){
 const linked=keys?.has(entry.key);
 return (!keys?.size || linked) && (linked || view.linkedItem===entry.key || reviewQueue(entry,now)!=='later') &&
  (!query || fuzzyMatches(query,[entry.id.toLowerCase(),entry.title.toLowerCase(),reviewShownState(entry).toLowerCase()]));
}
function ownerHasType(entry,{owner,type}){
 return rowOwners(entry).includes(owner) && rowTypes(entry).includes(type);
}
// A linked item that a save handed off waits for the snapshot that confirms it,
// unless its own save kept the row open with the result and the row has stayed open since.
function awaitsHandoff(key){
 const departure=saved.get(key);
 const ownRowOpen=departure?.ownSession===view.openSession && view.opened.has(key);
 return Boolean(departure?.handed && departure.awaitingSnapshot && !ownRowOpen && view.linkedItem===key);
}
function isListed(entry,filters){
 const {owner,show,type,sourceOwner}=filters;
 const key=entry.key,departure=saved.get(key);
 const pending=pendingSaves.get(key);
 if(!index.has(key) || pending?.toast || pending?.departing || awaitsHandoff(key)) return false;
 return (!departure || departure.readAnswer && entry.state!=='Done' ||
  departure.handed && entry.state!=='Open' || departure.question && entry.answering) &&
  availableForFilters(entry,filters) && (!owner || rowOwners(entry).includes(owner)) &&
  rowTypes(entry).includes(type) && (!sourceOwner || entry.sourceOwner===sourceOwner) &&
  (show==='all' || rowShows(entry).includes(show));
}
function updateReviewChips(rows,filters,matches,shown){
 const {owner,show,type}=filters;
 const answersWaiting=hasWaitingAnswers();
 const allOwners={...filters,owner:'',sourceOwner:''};
 const allShows={...filters,show:'all'},allTypeShows={...allShows,type:''};
 const anyOwnerShows={...allOwners,show:'all'},anyOwnerTypeShows={...anyOwnerShows,type:''};
 const owners=new Map(),types=new Map(),shows=new Map();
 const anyOwnerTypeCounts=new Map(),anyOwnerShowCounts=new Map();
 const eligibleOwners=new Set(),ownerTypes=new Set();
 const add=(counts,choices)=>{
  for(const value of choices) counts.set(value,(counts.get(value) ?? 0)+1);
 };
 for(const item of rows){
  const row=item.dataset,ownersForRow=rowOwners(row),typesForRow=rowTypes(row);
  const showsForRow=['all',...rowShows(row)];
  const typesForClick=showsForRow.includes(show) ? typesForRow : [];
  if(availableForFilters(row,filters)){
   if(typesForRow.includes(type)) for(const id of ownersForRow) eligibleOwners.add(id);
   if(ownersForRow.includes(owner)) for(const kind of typesForRow) ownerTypes.add(kind);
  }
  if(matches(item,allOwners)) add(owners,['',...ownersForRow.filter(Boolean)]);
  if(matches(item,allTypeShows)) add(types,typesForClick);
  if(matches(item,allShows)) add(shows,showsForRow);
  if(owner && matches(item,anyOwnerTypeShows)) add(anyOwnerTypeCounts,typesForClick);
  if(owner && matches(item,anyOwnerShows)) add(anyOwnerShowCounts,showsForRow);
 }
 const ownerRow=filterRow('owner'),showRow=filterRow('show'),typeRow=filterRow('type');
 filterControl.setVisible(ownerRow,[owner,...eligibleOwners].map(staffChipValue));
 for(const button of filterControl.buttons(ownerRow)){
  const id=filterControl.ownerId(button);
  filterControl.setCount(button,id===owner ? shown : owners.get(id) ?? 0);
 }
 const showCounts=owner && !ownerTypes.has(type) ? anyOwnerShowCounts : shows;
 for(const button of filterControl.buttons(showRow)){
  const value=filterControl.value(button);
  filterControl.setCount(button,value===show ? shown : showCounts.get(value) ?? 0);
 }
 for(const button of filterControl.buttons(typeRow)){
  const value=filterControl.value(button),kind=value==='all' ? '' : value;
  if(['investigations','question','response'].includes(kind))
   button.hidden=type!==kind && !(kind==='response' && answersWaiting);
  const resetsOwner=owner && !ownerTypes.has(kind);
  const counts=resetsOwner ? anyOwnerTypeCounts : types;
  filterControl.setCount(button,kind===type ? shown : counts.get(kind) ?? 0);
 }
}
function savedEntry(key,result){
 const entry=index.get(key);if(!entry) return;
 // A Done row that shows its own result stays in the index and shows its new state.
 if(result.state==='Done' && !result.retained){index.delete(key);return;}
 entry.state=result.state;entry.hiddenUntil=result.later;
 if(result.acknowledged) entry.unreadAnswer=false;
 if(result.answering!==undefined) entry.answering=result.answering;
 if(result.answerFollowup!==undefined) entry.answerFollowup=result.answerFollowup;
 if(result.type) entry.type=result.type;
}
function snapshotPrecedesSave(entry,result){
 if(!entry) return false;
 if(Date.parse(entry.updated)<Date.parse(result.updated)) return true;
 return entry.state===result.previousState && entry.updated===result.updated &&
  (result.previousUnreadAnswer===undefined || entry.unreadAnswer===result.previousUnreadAnswer);
}
function storeSavedVerdicts(){
 const verdicts=[...saved].filter(([,result])=>result.closes && result.awaitingSnapshot);
 try{
  if(verdicts.length) sessionStorage.setItem(savedVerdictsKey,JSON.stringify(verdicts));
  else sessionStorage.removeItem(savedVerdictsKey);
 }catch{}
}
try{
 for(const [key,result] of JSON.parse(sessionStorage.getItem(savedVerdictsKey) || '[]')){
  if(!snapshotPrecedesSave(index.get(key),result)) continue;
  saved.set(key,{...result,restored:true});savedEntry(key,result);
 }
}catch{}
storeSavedVerdicts();
const filterRow=name=>filterControl.row(content,name);
const showValues=filterControl.buttons(filterRow('show')).map(button=>filterControl.value(button));
const mountReviewRow=entry=>reviewCardSummary(entry,Number(content.dataset.titleLimit),
 entry.type==='bug' ? content.querySelector('[data-review-bug-icon]').innerHTML :
  filterRow('type').querySelector('[data-filter-value="'+entry.type+'"] .review-icon').outerHTML);
const missingReview='This review is no longer on the Review page.';
let missingCard=false,visibleReviewDraftKey='',hiddenCreated=null;
function reviewNotice(){return content.querySelector('[data-review-notice]');}
function syncReviewDraft(){
 const row=view.openItem,key=row?.dataset.key;
 const form=recordDetails(row)?.querySelector('[data-review-form]');
 const visible=row?.isConnected && !row.hidden && !pendingSaves.get(key)?.toast &&
  form?.elements.feedback?.type==='textarea' ? key : '';
 if(visibleReviewDraftKey && visibleReviewDraftKey!==visible)
  showReviewDraftNotice(visibleReviewDraftKey,reviewNotice());
 if(visible) hideReviewDraftNotice(visible);
 visibleReviewDraftKey=visible;
}
const view=createRecordTable({...reviewPlaceOptions,...reviewRecordLinks,content:()=>content,
 hasKey:key=>index.has(key) || Boolean(missingDeliveryEntry(key)),
 entries:allEntries,mount:mountReviewRow,mounted:()=>{loadBodies();syncReviewDraft();},
 retainDetailState:(previous,row)=>{
  const version=previous.dataset.bodyVersion;
  if(previous.dataset.bodyLoaded==='true' && version===content.dataset.version){
   row.dataset.bodyVersion=version;row.dataset.bodyLoaded='true';
  }
 },
 focusKey:()=>focusAfterLoad?.key,
 pinOpenRow:key=>!pendingSaves.has(key) && !awaitsHandoff(key),
 unmount:rememberItem,
 rememberItem,
 place:params=>{
  reviewPlace(params);
  if(params.get('type')==='bug') params.delete('type');
  const show=showValues.find(value=>value.toLowerCase()===params.get('show')?.toLowerCase());
  if(show) params.set('show',show);
 },
 selectShow:show=>showValues.includes(show) ? show : 'open',
 persistLinkedTarget:true,
 missingItem:()=>missingReview,
 resolveOwner:owner=>{
  const button=filterControl.buttons(filterRow('owner')).find(button=>
   filterControl.ownerId(button)===owner || button.dataset.ownerName===owner);
  return button ? filterControl.ownerId(button) : owner;
 },
 selectOwner:(rows,filters)=>!filters.owner || rows.some(({dataset:entry})=>
  availableForFilters(entry,filters) && ownerHasType(entry,filters)) ? filters.owner : '',
 shows:showValues,
 staffChipFilters:['owner'],
 emptyFilters:(root,{keys})=>[
  ...activeChipLabels(root,'[data-filter-row] [aria-pressed="true"]:not([data-filter-value="all"])'),
  ...(keys.size ? ['Linked reviews'] : []),
 ],
 firstFilter:root=>root.querySelector('#list-search'),
 keepVisible:({dataset:{key}})=>!pendingSaves.has(key) && Boolean(reviewDraftWords(key)),
 visible:isListed,
 sortValues:data=>data.sortValues===undefined ? entrySortValues(data) : undefined,
 applied:(items,filters,{rows,matches,count})=>{
  const {type,show}=filters;
  content.querySelector('table').pageData=()=>({
   columns:['Id','Type','Owner','Source','Item','State','Filed'],
   rows:(function*(){
    for(const item of items){
     if(!index.has(item.dataset.key) || !matches(item,filters)) continue;
     const entry=item.dataset;
     yield [entry.id,entry.type,entry.ownerName,entry.sourceName,entry.title,reviewShownState(entry),
      entry.filed ? new Date(entry.filed*1000).toISOString() : ''];
    }
   })()
  });
  content.dataset.show=show;
  if(view.openItem) missingCard=false;
  if(missingCard) showActionFailure(content.querySelector('[data-missing-item]'),missingReview);
  loadBodies();
  if(hiddenCreated){
   const row=rows.find(row=>row.dataset.key===hiddenCreated.key);
   const notice=reviewNotice();
   if(!index.has(hiddenCreated.key) || row && matches(row,filters) || notice.textContent!==hiddenCreated.text){
    if(notice.textContent===hiddenCreated.text) showActionFailure(notice);
    hiddenCreated=null;
   }
  }
  updateReviewChips(rows,filters,matches,count);
 }
});
async function afterRowAnimations(run,current=()=>true,pauseForTyping=()=>{}){
 while(current()){
  if(view.hasActiveRowAnimations){await view.settled();continue;}
  const pause=pauseForTyping();
  if(!pause) return run();
  await pause;
 }
}
// Wait for the table update and its row fades before a draft copy changes the layout.
presentReviewDraftCopy=update=>queueMicrotask(()=>{void afterRowAnimations(update);});
addEventListener('scroll',()=>{
 const waiting=scrollDepartures.size>0;
 for(const save of pendingSaves.values()){
  if(save.departing && !save.saved && !save.held && Math.abs(scrollY-save.top)>=innerHeight) scrollDepartures.add(save);
 }
 if(waiting || !scrollDepartures.size) return;
 void afterRowAnimations(()=>{
  let redraw=false;
  for(const save of pendingSaves.values()){
   if(!scrollDepartures.has(save) || save.saved) continue;
   save.departing=false;redraw=true;
  }
  scrollDepartures.clear();
  if(redraw) view.apply(false);
 });
},{passive:true});
function mountedRow(key){return content.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');}
function reviewRow(key){
 const item=view.openItem;
 return index.has(key) && item?.dataset.key===key ? item : mountedRow(key);
}
function rememberFocus(){
 const field=document.activeElement,row=field?.closest('[data-list-item]');
 if(!row) return null;
 const selector=field.id ? '#'+CSS.escape(field.id) : field.localName+['name','value','href','class'].map(name=>
  field.hasAttribute(name) ? '['+name+'="'+CSS.escape(field.getAttribute(name))+'"]' : '').join('');
 return {key:row.dataset.key,selector,position:[...row.querySelectorAll(selector)].indexOf(field),
  start:field.selectionStart,end:field.selectionEnd,direction:field.selectionDirection};
}
function restoreFocus(key){
 if(focusAfterLoad?.key!==key) return;
 if(document.activeElement!==document.body){focusAfterLoad=null;return;}
 const field=mountedRow(key)?.querySelectorAll(focusAfterLoad.selector)[focusAfterLoad.position];
 if(!field) return;
 const {start,end,direction}=focusAfterLoad;focusAfterLoad=null;
 field.focus({preventScroll:true});
 if(typeof field.setSelectionRange==='function' && typeof start==='number') field.setSelectionRange(start,end,direction);
}
function needsBody(row){
 const pending=saved.get(row.dataset.key);
 return !row.dataset.bodyLoaded && !pending?.retained && !(pending?.handed && pending.awaitingSnapshot);
}
function applyReviewSummary(row,entry){
 const next=mountReviewRow({...entry,order:Number(row.dataset.order)});
 const previous=row.querySelector('.list-row'),summary=next.querySelector('.list-row');
 const focused=previous.querySelector('.list-toggle')===document.activeElement;
 Object.assign(row.dataset,next.dataset);
 summary.classList.add('open');
 const toggle=summary.querySelector('.list-toggle');
 toggle.setAttribute('aria-expanded','true');
 previous.replaceWith(summary);
 return focused ? toggle : null;
}
function summaryEntry(summary,key){
 return summary && readIndex(JSON.parse(summary.textContent)).get(key);
}
function reviewSummary(text,key){
 const template=document.createElement('template');
 template.innerHTML=text;
 return summaryEntry(template.content.querySelector('[data-review-summary]'),key);
}
function applyReviewDetail(key,row,detail,text,bodyVersion=''){
 const template=document.createElement('template');
 template.innerHTML=text;
 const summary=template.content.querySelector('[data-review-summary]');
 let focus=null;
 if(bodyVersion && bodyVersion!==content.dataset.version){
  const entry=summaryEntry(summary,key);
  if(!entry) throw new Error('The item has no summary for its snapshot.');
  focus=applyReviewSummary(row,entry);
 }
 summary?.remove();
 installReviewBody(row,template.content);
 const departure=saved.get(key);
 if(departure?.closes && departure.awaitingSnapshot)
  detail.querySelector('[data-review-form]')?.remove();
 bindForm(row);
 syncReviewDraft();
 focus?.focus({preventScroll:true});
}
function loadBodies(refreshKey=''){
 view.opened.forEach(key=>{
  const row=view.openItem;
  const refresh=key===refreshKey;
  if(row?.dataset.key!==key || !index.has(key) || (!refresh && !needsBody(row))) return;
  const install=({text,version})=>{
   const current=view.openItem;
   if(current?.dataset.key!==key || !index.has(key)) return;
   const detail=recordDetails(current);
   const apply=(row,detail)=>applyReviewDetail(key,row,detail,text,version);
   view.itemError('');
   current.dataset.bodyLoaded='true';
   view.preserveRecordRowTop(()=>{
    view.presentItemRevision(current,text,apply,{force:version!==content.dataset.version});
    current.dataset.bodyVersion=version;
    drawSaveControls(detail.querySelector('[data-review-form]'));
    restoreFocus(key);
   });
  };
  const cached=refresh ? undefined : bodies.get(key);
  if(cached){install(cached);return;}
  if(bodyRequests.has(key)) return;
  drawSaveControls(recordDetails(row).querySelector('[data-review-form]'));
  const requestedIndex=index;
  const version=content.dataset.version;
  const prefetched=!refresh && firstRequest?.key===key && firstRequest.version===version;
  const result=prefetched ? firstRequest.result : requestReviewCard(key,version);
  if(prefetched) firstRequest=null;
  const current=()=>bodyRequests.get(key)===request && view.openItem?.dataset.key===key &&
   view.opened.has(key) && index.has(key) && !pendingSaves.has(key);
  const request=result
   .then(({response,text})=>{
    if(!current()) return;
    const bodyVersion=response.headers.get('X-Review-Version');
    const pageVersion=content.dataset.version;
    if(requestedIndex!==index && bodyVersion!==pageVersion){
     bodyRequests.delete(key);loadBodies();
     return;
    }
    if(response.status===404){
     const previous=reviewDrafts.get(key)?.previousBody;
     if(previous && reviewDraftWords(key)){
      retainedDrafts.add(key);
      const body={...previous,version:pageVersion};
      bodies.set(key,body);
      install(body);
      return;
     }
     missingCard=true;view.closeCard(key);view.applyAction();
     if(bodyVersion && bodyVersion!==pageVersion) void pageRefresh.refresh(true);
     return;
    }
    if(!response.ok) throw new Error('HTTP '+response.status);
    if(!bodyVersion) throw new Error('The item has no snapshot version.');
    if(text.includes(' data-review-card-unavailable>'))
     throw new Error('The item body is unavailable.');
    const body={version:bodyVersion,text};
    install(body);bodies.set(key,body);
    if(bodyVersion!==pageVersion) void pageRefresh.refresh(true);
   }).catch(error=>{
    if(current()){
     const item=view.openItem;
     item.dataset.bodyLoaded='failed';
     const loading=recordDetails(item).querySelector('[data-record-loading]');
     if(loading) loading.hidden=true;
     view.itemError('The item could not refresh: '+error.message);
    }
   })
   .finally(()=>{if(bodyRequests.get(key)===request) bodyRequests.delete(key);});
  bodyRequests.set(key,request);
 });
}
function rememberItem(row){
 rememberReviewDraft(recordDetails(row).querySelector('[data-review-form]'));
}
function recoveringForm(key,form){
 return recovering.has(key) && recovering.get(key).revision===form.elements.revision?.value;
}
function drawSaveControls(form){
 if(!form) return;
 const row=recordFromDetail(form),key=row.dataset.key;
 const pending=pendingSaves.has(key);
 setCardSubmitting(form,pending);
 if(pending) return;
 const disabled=row.dataset.bodyLoaded!=='true' || !index.has(key) || recoveringForm(key,form) ||
  form.hasAttribute('data-review-saved-draft');
 form.querySelectorAll('button').forEach(button=>button.disabled=disabled);
 if(!disabled) form.syncSendLabels?.();
}
function drawSaveState(key,form=recordDetails(reviewRow(key))?.querySelector('[data-review-form]')){
 if(!form) return;
 drawSaveControls(form);
 const pending=pendingSaves.get(key);
 const reason=pending ? pending.notice : reviewDrafts.get(key)?.message;
 showActionFailure(form.querySelector('[data-send-status]'),reason || view.actionNotice(recordFromDetail(form)));
}
function bindForm(row){
 const form=recordDetails(row).querySelector('[data-review-form]');if(!form || form.dataset.bound) return;
 form.dataset.bound='true';
 const key=row.dataset.key;
 drawSaveState(key,form);
 if(!form.elements.feedback) return;
 const send=async(outcome,data,_label,button)=>{
   const retrying=data.has('feedback_retry');
   const current=recordFromDetail(form);
   if(!view.canSubmit(form,data.get('row')) || view.openItem!==current || current.dataset.bodyLoaded!=='true' ||
    !index.has(key) || cardSubmitBlocked(form,!retrying && view.rowFading(key)) ||
    pendingSaves.has(key) || recoveringForm(key,form) || form.hasAttribute('data-review-saved-draft')) return;
   const row=current;
   recovering.delete(key);
   failedDelivery=null;
   const draftAtSubmit=rememberReviewDraft(form,true);
   const notice=reviewNotice();
   showActionFailure(notice);
   const validationQuestion=row.dataset.state==='Validating' && outcome==='question';
   const handed=row.dataset.type==='change' && ['validate','question','feedback'].includes(outcome);
   const showDetail=['question','feedback'].includes(outcome) && row.dataset.type==='change';
   const held=!retrying && content.dataset.undoEnabled==='true' && ['later','validate'].includes(outcome);
   const pending={saved:false,departing:false,held,toast:false,top:scrollY};
   pendingSaves.set(key,pending);pageRefresh.abandon();drawSaveState(key);
   reviewDraftsChanged();
   const request=view.startItemRequest(key),session=view.openSession;
   const closes=outcome==='later' || !['question','feedback','validate'].includes(outcome);
   const logPosition=view.holdLog();
   const submission=view.preserveRecordRowTop(()=>view.startAction(row));
   const hold=holdCard(row,hidden=>{
    pending.toast=hidden;
    if(hidden){pending.held=true;view.applyAction();}
   },{undoPressed(){
    const departing=pending.departing;
    pending.departing=false;
    view.applyAction();
    return ()=>{pending.departing=departing;};
   }});
   const reopened=()=>view.openItem?.dataset.key===key && view.opened.has(key) &&
    !view.currentItemRequest(request);
   const showResult=result=>{
    if(reopened()) view.applyAction();
    else view.showActionResult(row,submission,key,result);
   };
   const settle=async()=>{
    pendingSaves.delete(key);setCardSubmitting(form,false);drawSaveState(key);pageRefresh.changed();
    reviewDraftsChanged();
    if(logPosition && pending.departing && view.currentItemRequest(request)){
     if(!row.getClientRects().length) await view.rowSettled(row);
     if(view.currentItemRequest(request)){
      view.restoreLog(logPosition);
      window.dispatchEvent(new CustomEvent('review-log-restored',{detail:key}));
     }
    }
    if(isDeferredLink(key)){
     const link=deferredLink;
     await afterRowAnimations(()=>{
      deferredLink=null;
      followItemLink({inheritFilters:true});
     },()=>deferredLink===link && isDeferredLink(key));
    }else if(deferredLink?.href!==location.href){
     deferredLink=null;
     followItemLink({inheritFilters:true,unappliedOnly:true});
    }
   };
   const showFailure=message=>{
    setReviewDraftMessage(key,message);
    pendingSaves.delete(key);
    view.preserveRecordRowTop(()=>showResult({kind:'failure',message}));
   };
   const retainDeliveryCard=()=>{
    if(view.currentItemRequest(request))
     failedDelivery={entry:index.get(key),session,submission,edit:draftAtSubmit};
   };
   await saveReviewAction(data,{
   form,
   hold,
   sending:stored=>{if(stored){pending.departing=true;view.applyAction();}},
   receiver:sendActionReceiver(form,data,button),button,
   confirmedSave:result=>{
    pending.saved=true;
    bodies.delete(key);
    const currentForm=view.openItem?.dataset.key===key
     ? recordDetails(view.openItem).querySelector('[data-review-form]') : form;
    confirmReviewDraft(key,draftAtSubmit,confirmedReviewWords(data,result),currentForm);
   },
   kept:result=>{
    if(result.words_saved && !reviewDraftWords(key) && view.openItem?.dataset.key===key) view.closeCard(key);
    bodies.delete(key);
    pending.departing=false;
    pendingSaves.delete(key);
    view.preserveRecordRowTop(()=>showResult({kind:'success',message:''}));
   },
   saved:async result=>{
    const showOwnDetail=view.currentItemRequest(request) && showDetail && !result.detail_closed;
    const savedMessage=result.detail_unavailable && !showOwnDetail
     ? {kind:'failure',message:'Saved; the item could not refresh.'}
     : {kind:'success',message:''};
    if(showOwnDetail){
     view.startDeliveryWindow(request,result);
     let text=result.detail_html;
     if(typeof text!=='string' && ('delivery_pending' in result || result.detail_revision || result.detail_unavailable)){
      const {response,text:body}=await requestReviewCard(key,result.version,true);
      if(!response.ok || body.includes('data-review-card-unavailable'))
       throw new Error('The saved item body is unavailable.');
      text=body;
     }
     if(typeof text==='string' && view.currentItemRequest(request))
      view.preserveRecordRowTop(()=>view.installOwnItemResult(request,text,(item,detail)=>{
       delete item.dataset.bodyVersion;
       applyReviewDetail(key,item,detail,text);
      }));
    }
    if(validationQuestion){
     hold.restore();
     pendingSaves.delete(key);
     view.preserveRecordRowTop(()=>{
      if(result.detail_closed && !reopened()) view.closeCard(key);
      showResult(savedMessage);
     });
     return;
    }
    const waitState=outcome==='validate' ? 'Validating' : 'Waiting';
    const summary=outcome==='question' && typeof result.detail_html==='string'
     ? reviewSummary(result.detail_html,key) : undefined;
    const previousUnreadAnswer=row.dataset.unreadAnswer==='true';
    const marker={updated:row.dataset.updated,previousState:row.dataset.state,
     previousUnreadAnswer,readAnswer:outcome==='read' && previousUnreadAnswer,
     handed,state:result.state ?? (handed || outcome==='question' ? waitState : outcome==='later' ? row.dataset.state : 'Done'),
     type:result.type,answering:summary?.answering,answerFollowup:summary?.answerFollowup,
     later:result.later ?? (outcome==='later' ? Date.parse(data.get('later')) : 0),
     question:outcome==='question',acknowledged:outcome==='read' || outcome==='later' || outcome==='question',
     retained:showOwnDetail && result.state==='Done' ? index.get(key) : null,ownSession:showOwnDetail ? session : undefined,
     closes:result.detail_closed ?? (!handed && !['question','later'].includes(outcome)),awaitingSnapshot:true};
    const applySaved=()=>view.preserveRecordRowTop(()=>{
     hold.restore();
     if(!reopened() && !showOwnDetail && (outcome==='later' || !isDeferredLink(key))) view.closeCard(key);
     saved.set(key,marker);savedEntry(key,marker);
     if(marker.closes) storeSavedVerdicts();
     pendingSaves.delete(key);
     showResult(savedMessage);
     if(handed && parent!==window) parent.postMessage('for-you-completed',location.origin);
    });
    if(outcome==='later') await afterRowAnimations(applySaved);
    else applySaved();
   },
   failed:showFailure,
   unconfirmed:()=>{
    if(draftAtSubmit?.draft.feedback) retainDeliveryCard();
    // Show no reason while the page checks the outcome of the save.
    showFailure('');
   },
   deliveryFailed:message=>{
    retainDeliveryCard();
    showFailure(message);
   },
   undone:async message=>{
    pendingSaves.delete(key);
    showResult({kind:'undone',message});
    if(!view.currentItemRequest(request)) return;
    await view.rowSettled(view.openItem);
    if(view.currentItemRequest(request))
     recordDetails(view.openItem).querySelector('textarea[name="feedback"]')?.focus();
   },
   displayFailed:()=>{
    if(!view.currentItemRequest(request)) return;
    pendingSaves.delete(key);
    view.preserveRecordRowTop(()=>{
     if(closes){
      view.closeCard(key);
      showResult({kind:'failure',message:'Saved; the item could not refresh.'});
     }else{
      view.applyAction();
      view.savedItemError(request);
     }
    });
   },
   recover:async reason=>{
    if(!retainedDrafts.has(key)){
     const record=reviewDrafts.get(key);
     if(record && bodies.has(key)) record.previousBody=bodies.get(key);
     bodies.delete(key);
    }
    if(!view.currentItemRequest(request)){
     setReviewDraftMessage(key,reason);
     showReviewDraftNotice(key,notice);
     await settle();
     if(!pendingSaves.size) void pageRefresh.refresh(true);
     return;
    }
    const recovery={revision:data.get('revision')};
    recovering.set(key,recovery);
    const current=()=>recovering.get(key)===recovery;
    try{
     await recoverReviewRevision(reason,{
      form:recordDetails(reviewRow(key))?.querySelector('[data-review-form]') || form,
      notice,current,
      missing:()=>{
       showReviewDraftNotice(key,notice);
       showActionFailure(notice);
      },
      reload:async()=>{
       showFailure(reason);
       await settle();
       if(!current()) return;
       await pageRefresh.refresh(true);
       await bodyRequests.get(key);
       const fresh=view.openItem?.dataset.key===key && index.has(key) ? view.openItem : undefined;
       return {revision:recordDetails(fresh)?.querySelector('[name="revision"]')?.value,show:()=>fresh};
      }
     });
    }finally{
     if(current()){
      recovering.delete(key);
      const fresh=recordDetails(reviewRow(key))?.querySelector('[data-review-form]');
      drawSaveControls(fresh);
      reviewDraftsChanged();
     }
    }
   },
   finished:async conflict=>{
    if(conflict) return;
    await settle();
    if(!pendingSaves.size) void pageRefresh.refresh(true);
   }});
  };
 bindReviewForm(form,{zone:()=>content.dataset.zone,settings:()=>JSON.parse(content.dataset.later),send});
}
function bind(){view.replace(false);}
content.addEventListener('click',event=>{
 if(event.target.matches('[data-retry-review-read]')){
  const button=event.target,notices=content.querySelector('[data-review-source-notices]');
  notices.hidden=true;
  button.disabled=true;
  button.setAttribute('aria-busy','true');
  void pageRefresh.refresh(true).finally(()=>{
   notices.hidden=!notices.children.length;
   button.disabled=false;
   button.removeAttribute('aria-busy');
  });
  return;
 }
},true);
function revealNewItem(){
 if(!revealCreated || !index.has(revealCreated.key)) return false;
 const {key,id}=revealCreated;
 revealCreated=null;
 if(view.revealMatchingItem(key)) return true;
 const notice=content.querySelector('[data-review-notice]');
 const text='The current filters hide '+id+'.';
 hiddenCreated={key,text};
 notice.textContent=text;notice.hidden=false;
 return false;
}
async function refresh(_supersede=false,current=()=>true,pauseForTyping=()=>{}){
 try{
  return await refreshReview(current,pauseForTyping);
 }catch(error){
  if(current() && view.openItem) view.itemError('Review could not refresh: '+error.message);
  throw error;
 }finally{
  if(current() && content.hasAttribute('data-checking')) checkReviewSoon();
 }
}
let reviewCheckTimer;
function checkReviewSoon(){
 clearTimeout(reviewCheckTimer);
 reviewCheckTimer=setTimeout(()=>void pageRefresh.refresh(),1000);
}
async function refreshReview(current,pauseForTyping){
 const hasOpenDraft=()=>Boolean(recordDetails(view.openItem)?.querySelector(
  '[data-review-feedback-retry],[data-review-saved-draft]'));
 const canApply=()=>!pendingSaves.size && !dateTimePickerOpen(document) && !hasOpenDraft() && current();
 const options=()=>({cache:'no-store',signal:reviewRequestSignal()});
 const delivery=view.deliveryRequest(),query=new URLSearchParams({version:'1'});
 if(delivery) query.set('delivery',delivery.delivery);
 const response=await reviewFetch(location.pathname+'?'+query,options());
 if(!response.ok) throw new Error('HTTP '+response.status);
 const version=await response.json();
 if(current()){
  clearTimeout(reviewCheckTimer);
  content.toggleAttribute('data-checking',Boolean(version.checking));
 }
 const pause=pauseForTyping();
 if(pause) await pause;
 if(!current()) return;
 const newer=reloadForNewScript(version.script,()=>pendingSaves.size>0);
 if(newer) return newer;
 const sameVersion=version.version===content.dataset.version;
 if((version.facts || !sameVersion) && !currentReviewSnapshot(version.facts)) return;
 if(!canApply()) return;
 view.itemError('');
 const finishDelivery=async()=>{
  if(!delivery || version.delivery_pending!==false) return;
  await bodyRequests.get(delivery.key);
  if(canApply()) view.finishDeliveryWindow(delivery);
 };
 if(sameVersion){
  return afterRowAnimations(async()=>{
   for(const [key,result] of saved) if(result.later && Date.now()>=result.later) saved.delete(key);
   content.querySelectorAll('[data-body-loaded="failed"]').forEach(row=>delete row.dataset.bodyLoaded);
   if(view.openItem?.dataset.bodyLoaded==='failed') delete view.openItem.dataset.bodyLoaded;
   view.preserveRecordRowTop(()=>view.apply(false));revealNewItem();await finishDelivery();
   content.dispatchEvent(new Event('review-refreshed'));return version.facts;
  },canApply,pauseForTyping);
 }
 const fresh=await reviewFetch(location.pathname+'?'+new URLSearchParams({index:'1',version:version.version}),options());
 if(!fresh.ok) throw new Error('HTTP '+fresh.status);
 const payload=await fresh.json();
 if(!current() || !currentReviewSnapshot(payload.facts)) return;
 return afterRowAnimations(async()=>{
  view.preserveRecordRowTop(()=>applyReviewIndex(payload));
  await finishDelivery();
  return {...payload.facts,answeredAt:version.facts.answeredAt};
 },canApply,pauseForTyping);
}
function applyReviewIndex(payload){
 focusAfterLoad=rememberFocus();
 if(view.openItem) rememberItem(view.openItem);
 const previous=index;
 index=readIndex(payload.index);content.dataset.version=payload.version;
 retainedDrafts.clear();
 for(const [key,entry] of previous){
  if(index.has(key) || !reviewDraftWords(key)) continue;
  index.set(key,entry);
  retainedDrafts.add(key);
  const body=bodies.get(key) ?? reviewDrafts.get(key)?.previousBody;
  if(body) bodies.set(key,{...body,version:payload.version});
 }
 if(payload.presentation){
  content.dataset.zone=payload.presentation.zone;
  content.dataset.later=JSON.stringify(payload.presentation.later);
  content.dataset.titleLimit=payload.presentation.titleLimit;
  content.style.setProperty('--list-log-max-height',payload.presentation.logMaxHeightRem+'rem');
  content.dataset.requestTimeoutSeconds=payload.presentation.requestTimeoutSeconds ?? content.dataset.requestTimeoutSeconds;
  content.dataset.deliveryWindowSeconds=payload.presentation.deliveryWindowSeconds ?? content.dataset.deliveryWindowSeconds;
  content.dataset.cardFadeOutMs=payload.presentation.cardFadeOutMs;
  content.dataset.cardFadeInMs=payload.presentation.cardFadeInMs;
 }
 content.querySelector('[data-review-index]').textContent=JSON.stringify(payload.index);
 const notices=content.querySelector('[data-review-source-notices]');
 notices.replaceChildren(...(payload.notices || []).map(text=>{
  const line=document.createElement('li');showActionFailure(line,text);return line;
 }));
 notices.hidden=!notices.children.length;
 const retryRead=content.querySelector('[data-retry-review-read]');
 if(retryRead) retryRead.hidden=notices.hidden;
 for(const [key,body] of bodies){
  if(body.version===payload.version) continue;
  if(reviewDraftWords(key)) reviewDrafts.get(key).previousBody=body;
  bodies.delete(key);
 }
 const ownerRow=filterRow('owner'),pairs=new Map();
 const focusedOwner=ownerRow.contains(document.activeElement);
 for(const entry of index.values()){
  pairs.set(entry.owner,{name:entry.ownerName,label:colored(entry.ownerName,entry.ownerHtml)});
 }
 for(const entry of index.values()){
  if(entry.type==='bug') pairs.set(entry.sourceOwner,{name:entry.sourceName,label:colored(entry.sourceName,entry.sourceHtml)});
 }
 const selected=ownerRow.querySelector('[aria-pressed="true"]');
 const selectedId=selected && filterControl.ownerId(selected);
 const selectedName=selected?.dataset.ownerName;
 const stableSelection=selectedId && (selectedId!==selectedName || staffIdPattern.test(selectedId) ||
  serviceRequesterKeys.has(selectedId));
 if(stableSelection && !pairs.has(selectedId) && ![...pairs.values()].some(choice=>choice.name===selectedName)){
  const name=selectedName;
  const label=selected.cloneNode(true);
  label.querySelector('b').remove();
  pairs.set(selectedId,{name,label:label.innerHTML.trim()});
 }
 filterControl.updateOwners(ownerRow,new Map([...pairs].sort((a,b)=>a[1].name.localeCompare(b[1].name))));
 for(const [key,result] of saved){
  const entry=index.get(key);
  if(!entry && result.retained && view.opened.has(key)){
   index.set(key,result.retained);continue;
  }
  if(!entry || (result.later && Date.now()>=result.later)) {saved.delete(key);continue;}
  // The index supplies the state and update time for each row.
  const submitted=snapshotPrecedesSave(entry,result);
  if(!submitted && (entry.unreadAnswer || result.readAnswer)){saved.delete(key);continue;}
  if(!submitted && (result.restored || result.handed || entry.state!==result.state)){saved.delete(key);continue;}
  if(!result.closes && !result.question && !result.later && !submitted) saved.delete(key);
  else result.awaitingSnapshot=submitted;
 }
 storeSavedVerdicts();
 for(const [key,result] of saved) savedEntry(key,result);
 const openKey=view.openItem?.dataset.key;
 if(view.opened.has(openKey) && !index.has(openKey) && !missingDeliveryEntry(openKey)){
  missingCard=true;view.closeCard(openKey);
 }
 bind();
 const openedLink=view.retryLinks();
 if(!openedLink) view.apply(false);
 if(missingDeliveryEntry(openKey))
  drawSaveControls(recordDetails(view.openItem)?.querySelector('[data-review-form]'));
 if(focusAfterLoad) restoreFocus(focusAfterLoad.key);
 if(focusedOwner && (!ownerRow.contains(document.activeElement) || document.activeElement.hidden))
  ownerRow.querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});
 content.dataset.loaded='true';
 reviewDraftsChanged();
 revealNewItem();
 content.dispatchEvent(new Event('review-refreshed'));
}
bind();
const pageRefresh=createPageRefresh(refresh,()=>content.dataset.refreshSeconds);
if(content.hasAttribute('data-checking')) checkReviewSoon();
''' + page_frame.LIST_ITEM_DIALOG_SCRIPT + r'''
reviewDraftsChanged=()=>queueMicrotask(()=>{
 let changed=false;
 for(const key of retainedDrafts){
  if(reviewDraftWords(key) || pendingSaves.has(key)) continue;
  retainedDrafts.delete(key);
  if(view.openItem?.dataset.key===key) view.closeCard(key);
  index.delete(key);
  bodies.delete(key);
  changed=true;
 }
 if(changed){bind();view.apply(false);}
 try{
  const rows=[...sentWords];
  for(const [key,record] of reviewDrafts){
   if(!reviewDraftHeld(key) || !index.has(key)) continue;
   rows.push([key,record.edit,index.get(key),(bodies.get(key) ?? record.previousBody)?.text]);
  }
  if(rows.length) sessionStorage.setItem(draftKey,JSON.stringify(rows));
  else sessionStorage.removeItem(draftKey);
 }catch{}
});
followSentWords(sentWords,([key,edit,entry,text],message,result)=>{
 if(message!==null){
  const record=returnReviewWords(reviewDrafts,key,edit,message);
  if(text) record.previousBody={text,version:content.dataset.version};
  if(!index.has(key) && text){
   retainedDrafts.add(key);
   index.set(key,entry);
   bodies.set(key,record.previousBody);
   bind();
  }
  const form=recordDetails(reviewRow(key))?.querySelector('[data-review-form]');
  if(form) showReturnedReview(form,record);
  view.apply(false);
 }else if(!reviewDraftHeld(key) && result?.detail_closed){
  presentReviewSaveOutcome(key,{}, {...result,outcome:'saved'});
 }
 reviewDraftsChanged();
});
setInterval(updateHandoffAges,5000);
document.addEventListener('review-item-saved',()=>{
 const notice=content.querySelector('[data-review-notice]');
 notice.textContent='';notice.hidden=true;
 newItemRefresh=pageRefresh.refresh(true);
});
document.addEventListener('review-item-created',event=>{
 const {key,id,studio_report}=event.detail ?? {};
 if(typeof key!=='string' || typeof id!=='string') return;
 if(typeof studio_report==='string'){
  if(!URL.canParse(studio_report,location.origin)) return;
  const place=new URL(studio_report,location.origin);
  if(place.origin!==location.origin || place.pathname!=='/console/studio.html') return;
  const link=document.createElement('a');
  link.href='/console/?'+new URLSearchParams({page:'studio','at.studio':place.pathname+place.search+place.hash});
  link.target='_top';
  link.textContent='Open '+id+' on Studio';
  const notice=reviewNotice();
  notice.replaceChildren(link);notice.hidden=false;
  return;
 }
 revealCreated={key,id};
 revealNewItem();
 void newItemRefresh?.then(()=>{
  if(revealCreated?.key===key) void pageRefresh.refresh(true);
 });
});
function followItemLink(options){
 const legacy=new URLSearchParams(location.search).get('legacy');
 const legacyKey=view.itemLinkKey();
 if((legacy==='change' || legacy==='investigation') && legacyKey && !index.has(legacyKey)){
  const params=recordPlaceParams(reviewPlaceOptions);
  const owner=ownerQueryKeys.map(key=>params.get(key)).find(Boolean);
  const body=owner && !legacyKey.includes('/') ? owner+'/'+legacyKey : legacyKey;
  location.replace(location.pathname+'?'+new URLSearchParams({body,view:'card',legacy}));
  return true;
 }
 const linked = recordPlaceParams(reviewPlaceOptions);
 legacyReviewPlace(linked);
 const linkedItem = linked.get('jump') || linked.get('item');
 const linkedKey=recordItemLink(linked,reviewRecordLinks).key;
 if(linkedItem && !options?.unappliedOnly){
  const query=new URLSearchParams({filed:linkedItem});
  if(index.has(linkedKey)) query.set('indexed','1');
  if(recordItemKind(linked,reviewRecordLinks)==='id') query.set('item-kind','id');
  void reviewFetch(location.pathname+'?'+query,{cache:'no-store',signal:reviewRequestSignal()})
    .then(response=>response.ok ? response.json() : null)
    .then(filed=>{
      if(filed?.url && view.itemLinkKey()===linkedKey) location.replace(filed.url);
    }).catch(()=>{});
 }
 const applyLink=unappliedOnly=>view.followItemLink({...options,unappliedOnly,beforeJump:key=>{
  if(pendingSaves.has(key)) return false;
  const marker=saved.get(key);
  if(marker && !marker.closes && !marker.question && !marker.handed) saved.delete(key);
  return true;
 }});
 const key=view.hasActiveRowAnimations ? view.itemLinkKey() : null;
 if(!key || !content.querySelector('[data-record-motion-key="'+CSS.escape(key)+'"]'))
  return applyLink(options?.unappliedOnly);
 const href=location.href;
 void afterRowAnimations(()=>applyLink(true),()=>location.href===href);
 return true;
}
if(history.state?.recordTable) view.restorePlace();
else if(!followItemLink()){view.place();view.apply(true,{normalizeOwner:true});}
function isDeferredLink(key){return deferredLink?.key===key && deferredLink.href===location.href;}
function restorePlace(event){
 const key=view.itemLinkKey();
 if(pendingSaves.has(key)){
  deferredLink={key,href:location.href};return;
 }
 deferredLink=null;
 if(event.type==='hashchange' && !history.state?.recordTable && followItemLink({inheritFilters:true})) return;
 view.restorePlace(event);
}
addEventListener('popstate',restorePlace);
addEventListener('hashchange',restorePlace);
window.consoleNavigate=place=>{
 const target=new URL(place,location.href);
 location.hash=recordPlaceParams(reviewPlaceOptions,target).toString();
};
})(legacyReviewPlace);''')
# The fixed shell markup. A refresh reads only the index and card bodies, so a change here needs a reload.
SHELL_SHOW = 'open'
SHELL_SEARCH = (
    '<div class="record-filter-words"><label class="list-search-label" for="list-search">Search</label>'
    + '<input type="search" id="list-search" placeholder="Filter by id or words" data-reload-safe></div>')
SHELL_TYPE_CHIPS = (*(record_table.Chip(kind, icon(kind) + LABELS[kind]) for kind in TYPE_CHIPS),
                    *(record_table.Chip(kind, icon(kind) + LABELS[kind], hidden=True)
                      for kind in review_items.QUESTION_TYPES),
                    record_table.Chip('investigations', 'Bugs', hidden=True))
SHELL_FILTERS = ('<div class="review-queue">'
                 + record_table.chip_row('Type', SHELL_TYPE_CHIPS, 'all')
                 + '<template data-review-bug-icon>'+icon(ReviewType.BUG)+'</template>'
                 + record_table.chip_row('Show', SHOW_CHIPS, SHELL_SHOW))
SHELL_NOTICES = (
    '<div class="list-filters">'
    + '<button type="button" data-clear-linked-reviews aria-label="Clear linked reviews filter"'
    + ' aria-pressed="true" hidden>Linked reviews <span aria-hidden="true">×</span></button>'
    + '</div><p data-missing-item role="status" hidden></p><p data-hidden-action-status role="status" hidden></p>'
    + '<p data-review-notice role="status" hidden></p>')
SHELL_TABLE = (
    '<div class="list-table"><table aria-label="Review">' + CARD_COLUMNS + '<thead><tr>'
    + ''.join(f'<th scope="col" aria-sort="none"><button type="button" data-sort="{index}">{label}'
              + '<span data-sort-mark aria-hidden="true"></span></button></th>' for index, label in enumerate(HEADERS))
    + '</tr></thead><tbody data-window-before></tbody><tbody data-window-after></tbody>'
    + '</table><p data-empty hidden>No items in this view.</p></div></div></div>')
SHELL_PARTS = (SHELL_SEARCH, SHELL_FILTERS, SHELL_NOTICES, SHELL_TABLE, record_table.render_inline_detail(), page_frame.LIST_ITEM_DIALOG)
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, record_table.STYLE, record_table.DATE_TIME_STYLE,
                 STYLE, CARD_REQUEST_SCRIPT, *SHELL_PARTS, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)
