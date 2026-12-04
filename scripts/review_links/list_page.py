"""Show List records in the Studio and handle item actions."""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, tzinfo
from enum import Enum, StrEnum
from functools import cache, partial
from pathlib import Path
from typing import Literal, NamedTuple, NotRequired, TypedDict, cast
from urllib.parse import SplitResult, parse_qs, quote, unquote, urlsplit
from zoneinfo import ZoneInfo

from scripts.accounts import accounts
from scripts.lib import conf
from scripts.lib.file_lock import exclusive
from scripts.lib.user_zone import user_zone
from scripts.production import investigation, list_exchange, new_item_answer, record_store
from scripts.production import change_review, delivery_state, footer_counts, repeat_rule, staff, the_list
from scripts.production.the_list import list_time
from scripts.production.update_registration import RegistrationFailure
from scripts.review_links import change_browser, change_page, console, console_theme, fuzzy_search, go_ledger
from scripts.review_links import new_item_dialog, page_frame, page_version, pasted_image
from scripts.review_links import question_path, record_table, review_actions, review_events, review_items, review_legacy, review_link, review_page
from scripts.review_links.review_page import linked_review_keys as linked_review_keys, review_detail_keys
from scripts.review_links import review_save_bug, search_fold, settings_page, staff_names, studio_page
from scripts.review_links import question_record
from scripts.review_links.review_actions import ListFeedbackDelivery as ListFeedbackDelivery
from scripts.statusline import rebuild_row

PAGE_PATH = page_frame.LIST_PAGE_PATH
COUNTS_QUERY = "counts=1"
REVIEW_UNAVAILABLE = "Linked review status unavailable"
COUNTS_AND_LINKS_QUERY = COUNTS_QUERY + "&linked-reviews=1"
# The page reads the Closed rows after its first paint.
CLOSED_ROWS_QUERY = "closed-rows=1"
# Closed rows sort after every open row, and their panel ids never meet an open row's id.
CLOSED_ROW_ORDER = 1_000_000
NO_CHANGE_KEYS: frozenset[str] = frozenset()
_BOOTSTRAP_FORM_SECRET = secrets.token_bytes(32)
_list_producer_availability = the_list.ListProducerAvailabilityCache()
FIELD_LABELS = {
    "title": "Title", "owner": "Owner", "producer": "Producer", "unit": "Unit", "state": "State",
    "next_check": "Next check", "eta": "ETA", "blocked_by": "Blocked by", "related_to": "Related to",
    "requested_by": "Requested by", "next_step": "Next step", "latest_status": "Latest status",
    "evidence": "Evidence", "done_when": "Done when", "parked_until": "Parked until",
    "closing_words": "Closing words", "needs_me_sentence": "Needs me", "description": "Description",
    "item_type": "Type", "work_group": "Work group", "start_delay_hours": "Start",
    "marks": "Marks",
}
HEADERS = ("#", FIELD_LABELS["owner"], FIELD_LABELS["producer"], "Item",
           *(FIELD_LABELS[field] for field in ("state", "next_step", "eta")), "Tags")
# The Tags column sorts nothing; each sort button stands before it.
SORTED_HEADERS = HEADERS[:-1]
# The characters before the first scheme letter can belong to the previous URL.
ITEM_URL_BOUNDARY = re.compile(r'[\s<>"]|(?<![A-Za-z0-9+.-])[0-9+.-]*(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://')
BRACKETED_URL_HOST = re.compile(r"https?://[^/?#\[\]]*\[[^/?#\[\]]+\]", re.IGNORECASE)


class ItemUrlMatch(NamedTuple):
    start: int
    text: str
    address: SplitResult


def item_url_matches(text: str) -> Iterable[ItemUrlMatch]:
    if "://" not in text:
        return
    boundaries = ITEM_URL_BOUNDARY.finditer(text)
    boundary = next(boundaries, None)
    while boundary is not None:
        piece, boundary = boundary, next(boundaries, None)
        scheme = piece["scheme"]
        if scheme is None or scheme.lower() not in ("http", "https"):
            continue
        start, end = piece.start("scheme"), len(text)
        if boundary is not None:
            end = boundary.start("scheme" if boundary["scheme"] is not None else 0)
        candidate = text[start:end]
        url = candidate.rstrip(".,):!?;]*'")
        if "[" in url and "]" not in url:
            host = BRACKETED_URL_HOST.match(candidate)
            if host:
                url = host[0]
        try:
            address = urlsplit(url)
        except ValueError:
            continue
        if address.hostname:
            yield ItemUrlMatch(start, url, address)


def item_url_html(url: str, label: str, css: str = "item-url") -> str:
    return (f'<a class="{css}" href="{html.escape(url)}" target="_blank" rel="noopener">'
            + html.escape(label) + '</a>')


def item_text_html(text: str, *, paragraphs: bool = False, link_urls: bool = True) -> str:
    """Escape the text and render HTTP and HTTPS links."""
    render: Callable[[str], str] = html.escape
    if paragraphs:
        render = change_browser.question_paragraphs if "`" in text else change_browser.paragraph_text_html
    if "://" not in text:
        return render(text)
    links: dict[str, str] = {}
    parts: list[str] = []
    end = 0
    # Keep the URLs intact while the formatter reads paragraphs and inline markup.
    marker = "\0"
    while marker in text:
        marker += "\0"
    for match in item_url_matches(text) if link_urls else ():
        token = f"{marker}url{len(links)}{marker}"
        links[token] = item_url_html(match.text, match.text)
        parts.extend((text[end:match.start], token))
        end = match.start + len(match.text)
    parts.append(text[end:])
    prepared = "".join(parts)
    if paragraphs and "://" in prepared:
        # Keep the paragraph formatter from linking an address that this matcher skipped.
        separator = f"{marker}scheme{marker}"
        markup = render(prepared.replace("://", separator)).replace(separator, "://")
    else:
        markup = render(prepared)
    return re.sub(f"{marker}url[0-9]+{marker}", lambda match: links[match[0]], markup) if links else markup


class ListChip(StrEnum):
    """Item 941: one Show chip for each state, and Parked for the hidden items."""

    ALL = "all"
    NEW = "new"
    WORKING = "working"
    NEEDS_ME = "needs-me"
    # Item 1037: a question item is in one of three chips until it closes.
    # Question: the question waits for nate's answer.
    QUESTION = "question"
    # Answering: nate asked, and the producer has not answered.
    ANSWERING = "answering"
    # Answered: the answer is back for nate to read.
    ANSWERED = "answered"
    BLOCKED = "blocked"
    PAUSED = "paused"
    DELIVERED = "delivered"
    CLOSED = "closed"
    PARKED = "parked"

    @property
    def label(self) -> str:
        return self.value.replace("-", " ").capitalize()


# A Scheduled task waits for its start.
CHIP_BY_STATE = {
    the_list.ItemState.NEW: ListChip.NEW,
    # List 1103: a Queued item waits in its owner's queue; no one works on it yet.
    the_list.ItemState.QUEUED: ListChip.NEW,
    the_list.ItemState.WORKING: ListChip.WORKING,
    the_list.ItemState.ANSWERED: ListChip.ANSWERED,
    # The scheduler sets Working at the start time; until then no one works on the item.
    the_list.ItemState.SCHEDULED: ListChip.NEW,
    the_list.ItemState.DELIVERED: ListChip.DELIVERED,
    the_list.ItemState.CLOSED: ListChip.CLOSED,
}
CHIP_BY_MARK = {
    the_list.ItemMark.NEEDS_ME: ListChip.NEEDS_ME,
    the_list.ItemMark.NEW_ANSWER: ListChip.ANSWERED,
    the_list.ItemMark.BLOCKED: ListChip.BLOCKED,
    the_list.ItemMark.PAUSED: ListChip.PAUSED,
}
PRIMARY_MARK_BY_STATE = {the_list.ItemState.WORKING: the_list.ItemMark.PAUSED}
# The Show row shows these chips for a question item only when they hold an item.
QUESTION_CHIPS = (ListChip.QUESTION, ListChip.ANSWERING)
# With Type Question, the Show row has only the chips that a question item can have.
QUESTION_TYPE_CHIPS = (ListChip.ALL, ListChip.QUESTION, ListChip.ANSWERING, ListChip.ANSWERED, ListChip.CLOSED,
                       ListChip.PARKED)
# The row pill of an open question item names its chip.
QUESTION_PILLS = {ListChip.QUESTION: "state-needs-me", ListChip.ANSWERING: "state-working",
                  ListChip.ANSWERED: "state-answered"}
# Old links can name a Show chip that the model removed.
RETIRED_SHOWS = {"questions": ListChip.NEEDS_ME, "answers": ListChip.ANSWERED,
                 "producer-answering": ListChip.WORKING, "waiting-answer": ListChip.WORKING,
                 "morty-answering": ListChip.WORKING, "scheduled": ListChip.NEW,
                 "done": ListChip.CLOSED}

FILTER_FIELDS = {"type": "itemType", "show": "chip", "owner": "owner", "producer": "producer"}
FILTER_FACETS = record_table.filter_facets(FILTER_FIELDS)
STAFF_FILTERS = ("owner", "producer")
# The shared place script keeps its own fields, so the review page reads its type as before.
LIST_QUERY_FIELDS = (*record_table.LIST_QUERY_FIELDS, "type")
SEARCH_FIELDS = {"number": r"^#?l?(?=[0-9])", "ownerName": "", "title": "", "state": "",
                 "marks": "", "parkingLabel": "", "requestWords": ""}
PARKED_SEARCH_LABEL = search_fold.fold("Parked")
STATE_SEARCH_TEXT = {state: search_fold.fold(state.value)
                     for state in (*the_list.ItemState, *PRIMARY_MARK_BY_STATE.values())}
MARK_SEARCH_TEXT = {mark: search_fold.fold(mark.value) for mark in the_list.ItemMark}
# An old link can still name the retired Unread only filter as its Show value.
RETIRED_UNREAD_SHOW = "unread"
LINK_REVEAL_FIELDS = (("openQuestion", "true"),)
# Match the whitespace that String.trim removes.
QUERY_WHITESPACE = ("\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                    + "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")


def normalize_search_text(text: str) -> str:
    """Match the text that the browser reads from HTML attributes."""
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\0" in text:
        text = text.replace("\0", "\ufffd")
    return search_fold.fold(text)


class SearchText(NamedTuple):
    owner: str
    title: str
    request: str


def show_aliases() -> dict[str, dict[str, ListChip]]:
    aliases: dict[str, dict[str, ListChip]] = {}
    for show in ("", "*", "open", RETIRED_UNREAD_SHOW, *ListChip, *RETIRED_SHOWS):
        states = {"Closed": ListChip.CLOSED}
        if show in ("", "open", ListChip.ALL, RETIRED_UNREAD_SHOW):
            states.update({state.value: chip for state, chip in CHIP_BY_STATE.items()})
        if show == RETIRED_UNREAD_SHOW:
            states[""] = ListChip.ALL
        if show in RETIRED_SHOWS:
            states[""] = RETIRED_SHOWS[show]
        aliases[show] = states
    return aliases


SHOW_ALIASES = show_aliases()


def primary_mark(state: the_list.ItemState, marks: frozenset[the_list.ItemMark]) -> the_list.ItemMark | None:
    """Find the mark that replaces the saved state in the view."""
    mark = PRIMARY_MARK_BY_STATE.get(state)
    return mark if mark in marks else None


def list_chip(state: the_list.ItemState, *, parked: bool, unread_answer: bool = False, open_ask: bool = False,
              question: bool = False, open_followup: bool = False,
              marks: frozenset[the_list.ItemMark] = the_list.NO_ITEM_MARKS) -> ListChip:
    """Find the one Show chip. Needs me, Question and Answered hold what waits for nate, Parked the hidden items."""
    if question:
        return question_chip(state, parked=parked, unread_answer=unread_answer, open_ask=open_ask,
                             open_followup=open_followup, marks=marks)
    if state is the_list.ItemState.CLOSED:
        return ListChip.CLOSED
    if open_followup and not parked:
        # The producer has the next move on a follow-up.
        mark = primary_mark(state, marks)
        return CHIP_BY_MARK[mark] if mark is not None else ListChip.WORKING
    if the_list.ItemMark.NEW_ANSWER in marks and (unread_answer or not parked):
        return ListChip.ANSWERED
    if unread_answer or open_ask:
        return ListChip.NEEDS_ME
    if parked:
        return ListChip.PARKED
    return next((CHIP_BY_MARK[mark] for mark in the_list.ordered_marks(marks)), CHIP_BY_STATE[state])


def question_chip(state: the_list.ItemState, *, parked: bool, unread_answer: bool, open_ask: bool,
                  open_followup: bool, marks: frozenset[the_list.ItemMark]) -> ListChip:
    """Put a question item in Question, Answering or Answered until it closes (item 1037)."""
    if state is the_list.ItemState.CLOSED:
        # A closed question stays in view until nate reads its answer.
        return ListChip.ANSWERED if unread_answer else ListChip.CLOSED
    if open_followup and not parked:
        # nate asked a follow-up, and the producer has the next move.
        return ListChip.ANSWERING
    if (unread_answer or the_list.ItemMark.NEW_ANSWER in marks
            or state in (the_list.ItemState.ANSWERED, the_list.ItemState.DELIVERED)):
        return ListChip.ANSWERED
    if parked:
        return ListChip.PARKED
    if open_ask or the_list.ItemMark.NEEDS_ME in marks:
        return ListChip.QUESTION
    return ListChip.ANSWERING


def is_question(item: the_list.ListItem) -> bool:
    """Read a question item: its type is Question, or it is a native question."""
    return (the_list.item_type(item) is the_list.ItemType.QUESTION
            or the_list.question_item(item) is not the_list.NoQuestionItem.ORDINARY)


def show_chips(counts: Counter[str], *, item_type: str, show: str, show_closed: bool) -> list[record_table.Chip]:
    """Show each chip, with the question chips only where a question item can be (item 1037).

    The selected chip always shows. Closed is left out when the Studio setting hides closed items.
    """
    question_type = item_type == type_value(the_list.ItemType.QUESTION)
    return [record_table.Chip(chip.value, chip.label, counts[chip],
                              hidden=chip != show and ((chip not in QUESTION_TYPE_CHIPS) if question_type
                                                       else chip in QUESTION_CHIPS and not counts[chip]))
            for chip in ListChip if show_closed or chip is not ListChip.CLOSED]


class ListRecord(NamedTuple):
    """An item and the fixed producer ID that owns its record."""

    keeper: staff.StaffId
    item: the_list.ListItem

    @property
    def destination(self) -> investigation.ListDestination:
        return investigation.ListDestination(self.keeper, self.item.number)

    @property
    def key(self) -> str:
        return f"{self.keeper}/{self.item.id}"

    @property
    def browser_id(self) -> str:
        folder = the_list.list_folder_identity(self.keeper)
        return hashlib.sha256(bytes(folder) + b"\0" + self.item.id.encode()).hexdigest()[:24]


class TopPriority(Enum):
    """Whether a List view shows each producer's top priority item."""

    SHOWN = "the band, the row flag and the priority button"
    HIDDEN = "no top priority marks"


class TopPriorityMark(Enum):
    """The top priority mark of one open item in a List view."""

    HIDDEN = "no mark: the view shows none, or the item has no active producer"
    TOP_ITEM = "the flag: the item is the top priority item of its producer"
    MAKE_TOP = "the Make top priority button"


# Item 941: each state has its own pill color.
STATE_TONES = {the_list.ItemState.NEW: "state-new", the_list.ItemState.QUEUED: "state-new",
               the_list.ItemState.WORKING: "state-working",
               the_list.ItemState.DELIVERED: "state-delivered",
               the_list.ItemState.CLOSED: "state-closed", the_list.ItemState.ANSWERED: "room",
               the_list.ItemState.SCHEDULED: "scheduled"}
MARK_TONES = {the_list.ItemMark.NEEDS_ME: "state-needs-me", the_list.ItemMark.BLOCKED: "state-blocked",
              the_list.ItemMark.PAUSED: "state-paused", the_list.ItemMark.NEW_ANSWER: "state-answered"}
TOP_FLAG = ('<svg class="list-top-flag" viewBox="0 0 16 16" aria-hidden="true" focusable="false">'
            '<path d="M3 1v14h1.7V9.6h3.1l.6 1.4H13V3.4H9.2L8.6 2H4.7V1z"/></svg>')
TOP_ITEM_MARK_LABEL = 'role="img" aria-label="Top priority" title="Top priority"'
TOP_ITEM_MARK = f'<span class="list-top-mark" {TOP_ITEM_MARK_LABEL}>' + TOP_FLAG + '</span>'


def top_priority_mark(shown: TopPriority, members: staff.StaffSnapshot, item: the_list.ListItem) -> TopPriorityMark:
    """Read the top item at render time: a closed item, or one of another producer, is not a top item."""
    if shown is TopPriority.HIDDEN:
        return TopPriorityMark.HIDDEN
    producer = members.by_id(item.producer)
    # Only an active producer has a top item, so the item of any other row shows neither the flag nor the button.
    if (item.state == the_list.ItemState.CLOSED or producer is None or producer.kind != "producer"
            or producer.awaits_legacy_removal):
        return TopPriorityMark.HIDDEN
    top = producer.top_item
    return TopPriorityMark.TOP_ITEM if isinstance(top, staff.TopItem) and top.number == item.number else TopPriorityMark.MAKE_TOP


def records(*, include_closed: bool = False, sources: list[Path] | None = None,
            aliases: dict[Path, list[staff.StaffId]] | None = None) -> list[ListRecord]:
    """Read the list folders even when a producer has no current staff row."""
    found = (ListRecord(row.keeper, row.item)
             for row in the_list.display_list_records(include_closed=include_closed, sources=sources, aliases=aliases))
    return sorted(found, key=lambda entry: the_list.order(entry.item))


def awaits_check(item: the_list.ListItem) -> bool:
    """A Delivered report waits for Works or Not fixed."""
    return item.state is the_list.ItemState.DELIVERED and isinstance(item.report, the_list.ListReport)


def parked_for_delivery(item: the_list.ListItem) -> bool:
    return (item.parked_until is the_list.ParkUntilDelivered.DELIVERED
            and item.state is not the_list.ItemState.CLOSED)


def waiting_updates(request: console.NewsRequest) -> frozenset[str]:
    """Identify each unread update by its record and time."""
    entries = records(include_closed=True)
    keys = {key for entry in entries if entry.item.state is not the_list.ItemState.CLOSED
            for key in entry.item.reviews if change_review.split_row_key(key) is not None}
    changes = review_page.read_linked_changes(request.root, keys, staff.snapshot(), zone=user_zone()) if keys else {}
    updates: set[str] = set()
    for entry in entries:
        item = entry.item
        replies = the_list.unread_answer_ids(item)
        if isinstance(item.native_question, the_list.NativeQuestionItem) and replies:
            if isinstance(moment := item.unread_at, datetime):
                updates.add(f"{entry.key}/{moment.isoformat()}")
        elif (item.state not in (the_list.ItemState.CLOSED, the_list.ItemState.SCHEDULED)
              and isinstance(item.unread_since, datetime) and (not parked_for_delivery(item) or replies)):
            updates.add(f"{entry.key}/{item.unread_since.isoformat()}")
        if changes and item.state is not the_list.ItemState.CLOSED:
            for key, answer in item_changes(entry, changes).unread_answers().items():
                updates.add(f"{entry.key}/{key}/{change_answer_revision(answer)}")
    return frozenset(updates)


def owner_name(members: staff.StaffSnapshot, owner: the_list.ItemOwner) -> str:
    return str(owner) if isinstance(owner, the_list.UnassignedOwner) else members.page_name(owner)


def eta_text(eta: the_list.Eta, today: datetime) -> str:
    if isinstance(eta, datetime):
        return list_time(eta, today)
    if isinstance(eta, the_list.EtaRange):
        return list_time(eta.earliest, today) + " – " + list_time(eta.latest, today)
    return the_list.eta_text(eta)


def short_list_time(moment: datetime, zone: tzinfo | None) -> str:
    local = moment.astimezone(zone)
    return f"{local:%b} {local.day} {local:%H:%M %Z}"


@dataclass(frozen=True)
class UpcomingSeriesRun:
    selected: the_list.SeriesRun
    series: the_list.ScheduledSeries


@dataclass(frozen=True)
class ExhaustedSeries:
    series: the_list.ScheduledSeries


type DisplayedSchedule = the_list.NoSchedule | the_list.ScheduledRun | UpcomingSeriesRun | ExhaustedSeries


def schedule_display(item: the_list.ListItem) -> DisplayedSchedule:
    schedule = item.schedule
    if item.state is the_list.ItemState.SCHEDULED:
        if isinstance(schedule, the_list.ScheduledRun):
            return schedule
        if isinstance(schedule, the_list.ScheduledSeries):
            run = schedule.next_run()
            if isinstance(run, the_list.SeriesRun):
                return UpcomingSeriesRun(run, schedule)
            return ExhaustedSeries(schedule)
    return the_list.NoSchedule.UNSET


def schedule_label(schedule: DisplayedSchedule, today: datetime) -> str:
    if isinstance(schedule, the_list.ScheduledRun):
        return "Starts " + short_list_time(schedule.start, today.tzinfo)
    if isinstance(schedule, (UpcomingSeriesRun, ExhaustedSeries)):
        series = schedule.series
        words = series.describe()
        if isinstance(schedule, UpcomingSeriesRun):
            return words + " · next " + short_list_time(schedule.selected.run.start, today.tzinfo)
        return words + " · No next run"
    return ""


def displayed_work(item: the_list.ListItem, schedule: DisplayedSchedule) -> tuple[the_list.Eta, str]:
    if isinstance(schedule, the_list.ScheduledRun):
        return schedule.start, schedule.words
    if isinstance(schedule, UpcomingSeriesRun):
        return schedule.selected.run.start, schedule.selected.run.words
    if isinstance(schedule, ExhaustedSeries):
        return the_list.EtaStatus.NO_TIME_YET, schedule.series.first.words
    return item.eta, item.next_step


def check_row_html(item: the_list.ListItem, today: datetime, *, parked: bool) -> str:
    # A closed item has no next check to show.
    if parked or item.state == the_list.ItemState.CLOSED:
        return ""
    check = item.next_check
    if isinstance(check, datetime):
        value = html.escape(short_list_time(check, today.tzinfo))
        if check < today:
            return f'<small data-list-check><span class="warning">Check overdue {value}</span></small>'
        return f'<small data-list-check>Check {value}</small>'
    if isinstance(check, the_list.CheckCondition):
        return f'<small data-list-check>Check: {html.escape(check.text)}</small>'
    return ""


ETA_LINES = re.compile(r"([A-Z][a-z]{2} \d{1,2}) (\d{2}:\d{2} \S+)")


def eta_lines_html(text: str) -> str:
    """List 1088: a dated ETA shows the date on one line and the time under it."""
    if match := ETA_LINES.fullmatch(text):
        return f'<b>{html.escape(match[1])}</b> <small>{html.escape(match[2])}</small>'
    return html.escape(text)


def eta_cell_text(eta: the_list.Eta, today: datetime) -> str:
    if isinstance(eta, datetime):
        return short_list_time(eta, today.tzinfo)
    if isinstance(eta, date):
        return f"{eta:%b} {eta.day}"
    if isinstance(eta, the_list.EtaRange):
        return eta_cell_text(eta.earliest, today) + " – " + eta_cell_text(eta.latest, today)
    return the_list.eta_text(eta)


def parked_label(moment: datetime | the_list.ParkUntilDelivered, zone: tzinfo) -> str:
    # Keep the delivery value in the save response for existing List tabs.
    return short_list_time(moment, zone) if isinstance(moment, datetime) else question_path.write_later(moment)


def parking_notice_label(moment: datetime | the_list.ParkUntilDelivered, zone: tzinfo) -> str:
    def time_label(time: datetime) -> str:
        local = time.astimezone(zone)
        if local.hour or local.minute:
            return local.strftime("%Y-%m-%d %H:%M %Z")
        return local.date().isoformat()

    label = question_path.later_label(moment, time_label)
    return f"until {label}" if isinstance(moment, datetime) else label.lower()


def field_html(field: str, value: object, today: datetime, names: staff_names.StaffNames) -> str:
    if field == "marks":
        return ", ".join(the_list.ordered_marks(cast(frozenset[the_list.ItemMark], value))) or "None"
    if field in ("owner", "producer"):
        owner = cast(the_list.ItemOwner, value)
        return names.html(owner, owner_name(names.members, owner))
    if field == "eta":
        eta = cast(the_list.Eta, value)
        return item_text_html(eta.text) if isinstance(eta, the_list.EtaDescription) else html.escape(eta_text(eta, today))
    if field == "parked_until":
        if not isinstance(value, (datetime, the_list.ParkUntilDelivered)):
            return "Not parked"
        zone = today.tzinfo
        assert zone is not None
        return parked_label(value, zone)
    if isinstance(value, datetime):
        if field == "next_check":
            return html.escape(short_list_time(value, today.tzinfo))
        return html.escape(list_time(value, today))
    if isinstance(value, the_list.CheckCondition):
        return item_text_html(value.text)
    if field in ("next_step", "latest_status", "done_when", "closing_words", "description"):
        return item_text_html(cast(str, value) or "Not recorded", paragraphs=True)
    if field == "unit":
        reference = cast(str, value)
        member = names.members.by_id(staff.StaffId(reference))
        return names.html(reference, member.name if member is not None else "") or "Not recorded"
    if field == "blocked_by":
        dependencies = cast(tuple[the_list.ItemDependency, ...], value)
        return item_text_html(", ".join(f"L{entry.number} ({entry.condition})" for entry in dependencies)) or "None"
    if field == "related_to":
        return ", ".join(f"#{number}" for number in cast(tuple[int, ...], value)) or "None"
    if field in ("state", "requested_by"):
        return html.escape(cast(str, value)) or "Not recorded"
    if field == "start_delay_hours":
        return html.escape(start_delay_choice(cast(int, value)))
    return item_text_html(cast(str, value)) or "Not recorded"


def log_source_html(source: str, names: staff_names.StaffNames) -> str:
    label = names.html(source, owner_name(names.members, staff.StaffId(source)))
    return " <small>— " + label + "</small>"


def time_html(moment: datetime, today: datetime) -> str:
    return f'<time datetime="{moment.isoformat()}">{html.escape(short_list_time(moment, today.tzinfo))}</time>'


def log_row(index: str, moment: datetime, body: str, today: datetime, *,
            question: Literal["Question", "Answer"] | None = None) -> str:
    color_class = ''
    if question is not None:
        color_class = ' class="question"'
        body = f'<strong>{question}</strong>' + body
    return f'<li{color_class} data-log-index="{index}">' + time_html(moment, today) + '<div>' + body + '</div></li>'


def log_field_html(field: str, value: object, today: datetime, names: staff_names.StaffNames, evidence_id: str,
                   keeper: staff.StaffId) -> str:
    if field == "related_to":
        return ", ".join(f'<a data-list-linked-card aria-haspopup="dialog" href="{html.escape(item_link(keeper, number))}">'
                         + f'#{number}</a>' for number in cast(tuple[int, ...], value)) or "None"
    if field == "evidence":
        text = item_text_html(cast(str, value)) or "Not recorded"
        return f'<details class="log-evidence"><summary id="{evidence_id}">Details</summary><div>{text}</div></details>'
    return field_html(field, value, today, names)


def repeats_question(value: object, asked: frozenset[str]) -> bool:
    """Item 1029: a text that is the question, or its start, repeats the question."""
    text = value.strip().removesuffix("…").strip() if isinstance(value, str) else ""
    return bool(text) and any(words.startswith(text) for words in asked)


NO_ASKED_WORDS: frozenset[str] = frozenset()


def asked_words(item: the_list.ListItem) -> frozenset[str]:
    """Item 1029: the words of a question item's question, which its body and log show one time."""
    if the_list.question_item(item) is the_list.NoQuestionItem.ORDINARY:
        return frozenset()
    texts = (the_list.item_description(item), *(exchange.question for exchange in item.filed_exchanges))
    return frozenset(text.strip() for text in texts if text.strip())


def log_entry_html(change: the_list.ItemChange, index: int, today: datetime, names: staff_names.StaffNames,
                   fields: Mapping[str, object], evidence_id: str, keeper: staff.StaffId,
                   asked: frozenset[str] = NO_ASKED_WORDS) -> str:
    content = change.what
    by = log_source_html(the_list.source_without_clock(change.source), names)
    question: Literal["Question", "Answer"] | None = None
    if isinstance(content, the_list.FieldChange):
        heading = content.action + by
        body = f'<strong>{heading}</strong>'
        visible_fields = [(field, value) for field, value in fields.items()
                          if field != "schedule" and not repeats_question(value, asked)]
        if isinstance(schedule := fields.get("schedule"), (the_list.ScheduledRun, the_list.ScheduledSeries)):
            run = schedule.first if isinstance(schedule, the_list.ScheduledSeries) else schedule
            body += f'<p>Starts {html.escape(short_list_time(run.start, today.tzinfo))}</p>'
            if isinstance(schedule, the_list.ScheduledSeries):
                body += '<p>' + html.escape(schedule.rule.describe(run.start)) + '</p>'
            body += item_text_html(run.words, paragraphs=True)
            if isinstance(schedule, the_list.ScheduledSeries):
                for exception in schedule.exceptions:
                    if isinstance(exception.run, the_list.ScheduledRun):
                        body += f'<p>Run {exception.number} · {html.escape(short_list_time(exception.run.start, today.tzinfo))}</p>'
                        body += item_text_html(exception.run.words, paragraphs=True)
        if visible_fields:
            body += '<dl>' + ''.join(
                f'<dt>{names.role_label(field, FIELD_LABELS[field])}</dt><dd>{log_field_html(field, value, today, names, evidence_id, keeper)}</dd>'
                for field, value in visible_fields) + '</dl>'
    elif isinstance(content, the_list.PageFeedback):
        if not content.can_deliver():
            return ""
        label = ("Words for" if content.studio_save_notice else
                 {"pending": "Feedback for", "sent": "Feedback sent to", "alerted": "Feedback could not reach"}[content.state])
        if content.action_words_unconfirmed:
            label = "Feedback delivery unconfirmed to"
        recipients = " and ".join(names.html(identity, owner_name(names.members, identity))
                                  for identity in content.recipient_ids(keeper))
        body = label + " " + recipients + by
        body += item_text_html(content.words, paragraphs=True)
    elif isinstance(content, the_list.QuestionAnswered):
        question = "Answer"
        body = " to question " + html.escape(content.question_id) + by
    elif isinstance(content, the_list.ReturnedAnswer):
        question = "Answer"
        body = by + item_text_html(content.words, paragraphs=True)
    elif isinstance(content, the_list.QuestionClosed):
        question = "Question"
        body = (" " + html.escape(content.question.question_id) + " closed with the item" + by
                + item_text_html(content.question.words, paragraphs=True))
    elif isinstance(content, the_list.MarkedRead):
        body = "Marked read" + by
    elif isinstance(content, the_list.Reopened):
        body = "Reopened" + by
    elif isinstance(content, the_list.UnparkedForDelivery):
        reason = content.reason
        body = ("Unparked because change " + html.escape(reason.key) + " is ready."
                if isinstance(reason, the_list.LinkedChangeDelivered)
                else "Unparked because the item was delivered.")
        body += by
    elif isinstance(content, the_list.Unparked):
        body = "Unparked" + by
    elif isinstance(content, the_list.ReviewLinksChanged):
        body = content.action + ": " + html.escape(", ".join(content.keys)) + by
    elif isinstance(content, the_list.EvidenceCopyRemoved):
        body = f"Removed the migration copy of {content.copy} from {FIELD_LABELS['evidence']}" + by
    elif isinstance(content, the_list.AskWithdrawn):
        body = f"Ask {html.escape(content.ask.ask_id)} withdrawn" + by + " " + html.escape(content.reason)
    elif isinstance(content, (the_list.AskOpened, the_list.GoGiven)):
        ask = content.ask
        target = names.html(ask.target, owner_name(names.members, ask.target))
        if isinstance(content, the_list.AskOpened):
            body = "Asked nate for " + ("a go" if ask.kind is the_list.AskKind.GO else "approval") + by + ": "
        else:
            body = f"<strong>{ASK_BUTTONS[ask.kind]}</strong>" + by + ": "
        body += item_text_html(ask.what) + " → " + target
    elif isinstance(content, the_list.GoNotDelivered):
        recipient = names.html(content.recipient, owner_name(names.members, content.recipient))
        body = "Go not delivered to " + recipient + by + ": " + item_text_html(content.ask.what)
    elif isinstance(content, the_list.GoStateChanged):
        ask = content.ask
        body = f"Go request {html.escape(ask.ask_id)} is {html.escape(ask.state.replace('_', ' '))}" + by
        if isinstance(ask.status, the_list.GoResult):
            body += ": " + item_text_html(ask.status.result)
    elif isinstance(content, str):
        body = item_text_html(content) + by
    else:
        return ""
    return log_row(str(index), change.time, body, today, question=question)


class ItemLog(NamedTuple):
    markup: str
    url_candidates: list[the_list.ItemChange]


def item_log(record: ListRecord, today: datetime, names: staff_names.StaffNames,
             unread_answers: frozenset[the_list.UnreadAnswerId], *,
             extra_rows: Sequence[tuple[datetime, str]] = ()) -> ItemLog:
    item = record.item
    row_id = html.escape(record.key.replace("/", "-"), quote=True)
    answers = {question.question_id for question in item.questions if question.answer is not None}
    answer_entries: dict[str, the_list.ItemChange] = {}
    rows: list[tuple[datetime, str]] = []
    url_candidates: list[the_list.ItemChange] = []
    asked = asked_words(item)
    for index, (change, fields) in enumerate(zip(item.log, the_list.log_field_changes(item), strict=True)):
        content = change.what
        if isinstance(content, the_list.QuestionAnswered) and content.question_id in answers:
            answer_entries[content.question_id] = change
        elif isinstance(content, the_list.ReviewLinksChanged) and item.question_kind is not the_list.NoQuestionItem.ORDINARY:
            continue
        elif not the_list.is_page_request_receipt(change):
            markup = log_entry_html(change, index, today, names, fields, f"list-evidence-{row_id}-{index}", record.keeper, asked)
            rows.append((change.time, markup))
            if ("://" in markup or isinstance(content, (the_list.AskOpened, the_list.GoGiven, the_list.GoNotDelivered))
                    and "://" in content.ask.why):
                url_candidates.append(change)
    for question in item.questions:
        answer = question.answer
        identity = question.question_id
        if item.question_kind is the_list.NoQuestionItem.ORDINARY and (answer is None or identity in unread_answers):
            continue
        asked = datetime.fromisoformat(question.asked_at).astimezone(UTC)
        question_body = " " + html.escape(identity) + log_source_html("nate", names)
        rows.append((asked, log_row(f"{identity}-asked", asked,
                                   question_body + item_text_html(question.words, paragraphs=True), today,
                                   question="Question")))
        if answer is not None:
            answer_entry = answer_entries.get(identity)
            answered = (answer_entry.time if answer_entry is not None
                        else datetime.fromisoformat(answer.answered_at).astimezone(UTC))
            source = (the_list.source_without_clock(answer_entry.source) if answer_entry is not None
                      else question.recipient_id(record.keeper))
            answer_body = log_source_html(source, names)
            rows.append((answered, log_row(f"{identity}-answered", answered,
                                           answer_body + item_text_html(answer.text, paragraphs=True), today,
                                           question="Answer")))
    rows.reverse()
    rows.extend(extra_rows)
    if (extra_rows or answers.difference(unread_answers)
            or (item.questions and item.question_kind is not the_list.NoQuestionItem.ORDINARY)):
        rows.sort(key=lambda row: row[0], reverse=True)
    return ItemLog(''.join(markup for _, markup in rows), url_candidates)


def item_link(keeper: staff.StaffId, number: int, *, only_item: bool = False) -> str:
    return page_frame.list_item_fragment(keeper, number, only_item=only_item)


class NoSignedPriority(Enum):
    ABSENT = "the form has no observed top priority"


type SignedPriority = staff.PriorityRevision | staff.LegacyTopPriority | NoSignedPriority


NO_TYPE = "no-type"


def type_icon(kind: the_list.ItemType | the_list.NoItemType, *,
              draw_icon: Callable[[str], str] = page_frame.item_type_icon) -> str:
    """Draw the icon before the title if the item has a type."""
    if isinstance(kind, the_list.NoItemType):
        return ""
    icon, color = page_frame.ITEM_TYPE_STYLES[kind.value.lower()]
    return (f'<span class="list-type" role="img" aria-label="{kind.value}" title="{kind.value}" '
            + f'data-item-type="{kind.value.lower()}" style="color:{color}">' + draw_icon(icon) + '</span>')


def type_value(kind: the_list.ItemType | the_list.NoItemType) -> str:
    """Name a type in the row data and the type query."""
    return NO_TYPE if isinstance(kind, the_list.NoItemType) else kind.value.lower()


TYPE_VALUES = frozenset(type_value(kind) for kind in the_list.ItemType)


def type_chips(counts: Counter[str], *, untyped: bool) -> list[record_table.Chip]:
    """Show All, then each type with its icon and count, then No type while an item has no type (item 753)."""
    chips = [record_table.Chip("all", "All", counts["all"])]
    for kind in the_list.ItemType:
        value = type_value(kind)
        icon, color = page_frame.ITEM_TYPE_STYLES[value]
        label = f'<span class="list-type-chip" style="color:{color}">' + page_frame.item_type_icon(icon) + '</span>' + kind.value
        chips.append(record_table.Chip(value, label, counts[value]))
    if untyped:
        chips.append(record_table.Chip(NO_TYPE, "No type", counts[NO_TYPE]))
    return chips


def state_badge(state: the_list.ItemState) -> str:
    return f'<span class="list-state {STATE_TONES.get(state, "muted")}">{html.escape(state.value)}</span>'


def item_state_badges(item: the_list.ListItem, chip: ListChip | None = None) -> str:
    """Show the primary state and the other marks of the item."""
    primary = primary_mark(item.state, item.marks)
    if primary is not None:
        badge = f'<span class="list-state {MARK_TONES[primary]}">{primary.value}</span>'
    elif not item.marks and chip is not None and chip in QUESTION_PILLS:
        badge = f'<span class="list-state {QUESTION_PILLS[chip]}">{html.escape(chip.label)}</span>'
    else:
        badge = state_badge(item.state)
    pills = [badge]
    for mark in the_list.ordered_marks(item.marks):
        if mark is primary:
            continue
        answer = ' data-new-answer' if mark is the_list.ItemMark.NEW_ANSWER else ''
        pills.append(f'<span class="list-state {MARK_TONES[mark]}" data-item-mark{answer}>{mark.value}</span>')
    return "".join(pills)


def state_note_html(item: the_list.ListItem) -> str:
    """Say under the state pill what nate does for a Needs me item, or the other items a Blocked item waits for.

    An After link names its wait in the waits line, so this note names only the other dependencies.
    """
    others = [str(dependency.number) for dependency in item.blocked_by
              if dependency.condition != the_list.AFTER_CONDITION]
    if the_list.ItemMark.NEEDS_ME in item.marks and item.needs_me_sentence:
        mark = the_list.ItemMark.NEEDS_ME
        words = "You: " + html.escape(item.needs_me_sentence)
    elif the_list.ItemMark.BLOCKED in item.marks and others:
        mark = the_list.ItemMark.BLOCKED
        words = "Waits for " + ("item " + others[0] if len(others) == 1
                                else "items " + ", ".join(others[:-1]) + " and " + others[-1])
    else:
        return ""
    return (f'<small class="list-state-note {MARK_TONES[mark]}" data-state-note="{mark.value}">'
            f'{words}</small>')


def needs_me_html(item: the_list.ListItem) -> str:
    """Show first in an open Needs me item the same sentence as the row note."""
    if the_list.ItemMark.NEEDS_ME not in item.marks or not item.needs_me_sentence:
        return ""
    return ('<section class="list-needs-me" data-needs-me><p><strong>You:</strong> '
            + html.escape(item.needs_me_sentence) + '</p></section>')


def shows_eta(item: the_list.ListItem, eta: the_list.Eta, *, scheduled: bool) -> bool:
    """Show a time only for Working or scheduled work; the model gives other states no ETA."""
    return not isinstance(eta, the_list.EtaStatus) and (scheduled or item.state == the_list.ItemState.WORKING)


def eta_sort_value(eta: the_list.Eta, today: datetime, *, timed: bool) -> tuple[int, float | str]:
    """Sort times first, then other ETA words, then the dashes."""
    if not timed:
        return (2, "")
    due = the_list.eta_due(eta)
    return (0, due.timestamp()) if due is not None else (1, eta_text(eta, today).casefold())


def item_card_href(entry: ListRecord) -> str:
    link = item_link(entry.keeper, entry.item.number)
    return html.escape(link + "&reveal=1" if entry.item.state is the_list.ItemState.CLOSED else link)


def numbered_item_link(entry: ListRecord) -> str:
    """Link the item number to its card and follow it with the plain title; each title starts at the same place."""
    return (f'<a data-list-linked-card aria-haspopup="dialog" href="{item_card_href(entry)}">#{entry.item.number}</a> '
            + f'<span>{html.escape(entry.item.title)}</span>')


def list_item_link(keeper: staff.StaffId, number: int, found: the_list.ListItem | None, words: str = "") -> str:
    """Link an item number and its words to the item card; a missing item says so."""
    if found is None:
        return (f'<a data-list-linked-card aria-haspopup="dialog" href="{html.escape(item_link(keeper, number))}">'
                + f'#{number} not found</a>')
    return (f'<a data-list-linked-card aria-haspopup="dialog" href="{item_card_href(ListRecord(keeper, found))}">'
            + f'#{number} {html.escape(words or found.title)}</a>')


def titled_item_link(entry: ListRecord) -> str:
    return (f'<a class="list-top-link" data-record-jump href="{item_card_href(entry)}">'
            f'#{entry.item.number} {html.escape(entry.item.title)}</a>')


@dataclass(frozen=True)
class ListFormRequestPrefix:
    """Identify the form and the item state and recipients it signs."""

    nonce: str
    seen_update: the_list.UnreadUpdate | the_list.NoUnreadUpdate
    recipient: the_list.FeedbackRecipient = the_list.LegacyFeedbackRecipient.KEEPER
    repair: the_list.RepairRevision | the_list.NoRepairRevision = the_list.NoRepairRevision.ABSENT
    ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
    priority: SignedPriority = NoSignedPriority.ABSENT
    priority_producer: the_list.FeedbackRecipient = the_list.LegacyFeedbackRecipient.KEEPER
    linked_answers: str = ""

    @classmethod
    def parse(cls, request: str) -> tuple[ListFormRequestPrefix, str]:
        """Read the signed prefix and its optional retry suffix."""
        match = re.fullmatch(r"(?P<nonce>[a-f0-9]{32})(?P<update>[a-f0-9]{64})?" +
                             r"(?::(?P<linked_answers>[a-f0-9]{64}))?" +
                             r"(?:!(?P<repair>[a-f0-9]{64}))?(?:@(?P<ask>[a-f0-9]{64}))?" +
                             r"(?:\^(?P<priority>[a-f0-9]{32}|legacy)(?::(?P<priority_producer>[^~.\s]+))?)?" +
                             r"(?:~(?P<escaped>\.)?(?P<recipient>[^.\s]+))?" +
                             r"(?P<retry>\.[a-f0-9]{32})?", request)
        if match is None:
            raise question_record.AnswerRefused("the List request does not match this page")
        fingerprint = match["update"]
        recipient: the_list.FeedbackRecipient = the_list.LegacyFeedbackRecipient.KEEPER
        if value := match["recipient"]:
            try:
                recipient = the_list.staff_id(unquote(value) if match["escaped"] else value, "producer")
            except the_list.ListError as error:
                raise question_record.AnswerRefused("the List request does not match this page") from error
        update = the_list.UnreadUpdate(fingerprint) if fingerprint else the_list.NoUnreadUpdate.ABSENT
        repair = the_list.RepairRevision(match["repair"]) if match["repair"] else the_list.NoRepairRevision.ABSENT
        ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
        if value := match["ask"]:
            ask_signature = the_list.ListQuestionSignature(value)
        priority = staff.read_priority_revision(match["priority"]) if match["priority"] else NoSignedPriority.ABSENT
        priority_producer = recipient
        if value := match["priority_producer"]:
            try:
                priority_producer = the_list.staff_id(unquote(value), "producer")
            except the_list.ListError as error:
                raise question_record.AnswerRefused("the List request does not match this page") from error
        return cls(match["nonce"], update, recipient, repair, ask_signature, priority, priority_producer,
                   match["linked_answers"] or ""), match["retry"] or ""

    def format(self) -> str:
        update = self.seen_update
        unread = update.fingerprint if isinstance(update, the_list.UnreadUpdate) else ""
        repair = "!" + self.repair.digest if isinstance(self.repair, the_list.RepairRevision) else ""
        linked = ":" + self.linked_answers if self.linked_answers else ""
        prefix = self.nonce + unread + linked + repair
        if isinstance(self.ask_signature, str):
            prefix += "@" + self.ask_signature
        if self.priority is not NoSignedPriority.ABSENT:
            prefix += f"^{self.priority}"
            if self.priority_producer is not the_list.LegacyFeedbackRecipient.KEEPER and self.priority_producer != self.recipient:
                producer = quote(self.priority_producer, safe="").replace(".", "%2E").replace("~", "%7E")
                prefix += ":" + producer
        if self.recipient is the_list.LegacyFeedbackRecipient.KEEPER:
            return prefix
        recipient = self.recipient
        # Keep the retry suffix separate from the recipient.
        if "." in recipient or any(char.isspace() for char in recipient):
            recipient = "." + quote(recipient, safe="").replace(".", "%2E")
        return f"{prefix}~{recipient}"


def signed_token(secret: str, keeper: str, identity: str, prefix: str) -> str:
    return hmac.new(secret.encode(), f"list:{keeper}:{identity}:{prefix}".encode(), hashlib.sha256).hexdigest()


def bootstrap_form_secret(root: Path) -> str:
    """Sign List forms before a console manifest exists."""
    return hmac.new(_BOOTSTRAP_FORM_SECRET, bytes(root.resolve()), hashlib.sha256).hexdigest()


def form_secret(root: Path) -> str:
    try:
        return change_browser.browser_manifest(root / change_page.CONSOLE_FOLDER)[0]
    except FileNotFoundError:
        return bootstrap_form_secret(root)


def request_token(root: Path, keeper: str, identity: str, prefix: str) -> str:
    """Create a token that remains valid across processes."""
    secret = change_browser.browser_manifest(change_page.console_folder(root))[0]
    return signed_token(secret, keeper, identity, prefix)


def signed_item_request(entry: ListRecord, secret: str, *,
                        ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT,
                        priority: SignedPriority = NoSignedPriority.ABSENT, change_read: str = '') -> tuple[str, str]:
    request = ListFormRequestPrefix(secrets.token_hex(16), the_list.unread_update(entry.item),
                                    feedback_recipient(entry.item), entry.item.repair_revision, ask_signature,
                                    priority, entry.item.producer, change_read_digest(change_read)).format()
    return request, signed_token(secret, entry.keeper, entry.item.id, request)


def signed_edit_request(entry: ListRecord, secret: str) -> tuple[str, str]:
    request = secrets.token_hex(16)
    return request, signed_token(secret, entry.keeper, entry.item.id, request)


class SignedTagRequest(TypedDict):
    request: str
    token: str


class SignedFeedbackRequest(SignedTagRequest):
    change_read: str


class ListSignatures(TypedDict):
    item: str
    keeper: str
    id: str
    edit: SignedTagRequest | None
    feedback: SignedFeedbackRequest | None
    go: dict[str, str]
    link: NotRequired[SignedTagRequest]


def item_signatures(entry: ListRecord, secret: str) -> ListSignatures:
    edit: SignedTagRequest | None = None
    if entry.item.state is not the_list.ItemState.CLOSED:
        request, token = signed_edit_request(entry, secret)
        edit = {"request": request, "token": token}
    return {"item": entry.browser_id, "keeper": entry.keeper, "id": entry.item.id,
            "edit": edit, "feedback": None, "go": {}}


def signed_tag_request(root: Path, keeper: staff.StaffId, identity: str) -> SignedTagRequest:
    item = the_list.load(keeper, identity)
    if item.state == the_list.ItemState.CLOSED:
        raise ValueError("the List item is closed")
    request, token = signed_item_request(ListRecord(keeper, item), form_secret(root))
    return {"request": request, "token": token}


def signed_form_fields(entry: ListRecord, secret: str, *,
                       ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT,
                       priority: SignedPriority = NoSignedPriority.ABSENT, change_read: str = '',
                       signatures: ListSignatures | None = None) -> str:
    request, token = signed_item_request(entry, secret, ask_signature=ask_signature, priority=priority, change_read=change_read)
    if signatures is not None:
        signatures["feedback"] = {"request": request, "token": token, "change_read": change_read}
    fields = {"keeper": entry.keeper, "id": entry.item.id, "request": request, "token": token}
    if change_read:
        fields["change_read"] = change_read
    return ''.join(f'<input type="hidden" name="{name}" value="{html.escape(value, quote=True)}">'
                   for name, value in fields.items())


def feedback_recipient(item: the_list.ListItem) -> staff.StaffId:
    if (the_list.question_item(item) is not the_list.NoQuestionItem.ORDINARY
            and not isinstance(item.owner, the_list.UnassignedOwner)):
        return item.owner
    return item.producer

def unconfirmed_list_words(item: the_list.ListItem) -> Iterable[tuple[str, the_list.PageFeedback]]:
    """Find each action request and its words that still need confirmation."""
    for notice in the_list.feedback_requests(item).values():
        if isinstance(notice.priority, the_list.PriorityWordsRequest) and notice.priority.save is the_list.PriorityWordsSave.NOT_SAVED:
            continue
        if notice.state == "sent" and not notice.action_words_unconfirmed:
            continue
        if notice.action == "action-words":
            yield notice.request.removesuffix("-words"), notice
        elif notice.carries_action_words:
            yield notice.request, notice


def saved_words_retry_source(entry: ListRecord) -> str:
    """Allow an open card to look for saved words without reading Go records for every row."""
    if any(ask.go_id for ask in entry.item.asks) or any(unconfirmed_list_words(entry.item)):
        return '<template data-saved-words-retries></template>'
    return ''


REPEAT_CHOICES = (
    ("none", "Does not repeat"), ("daily", "Daily"), ("weekly", "Weekly"),
    ("monthly", "Monthly"), ("yearly", "Annually"),
    ("weekdays", "Every weekday (Monday to Friday)"), ("custom", "Custom…"),
)


def schedule_fields(entry: ListRecord, schedule: DisplayedSchedule,
                    members: staff.StaffSnapshot, key: str, zone: ZoneInfo) -> str:
    owner = html.escape(owner_name(members, entry.item.owner))
    producer = html.escape(owner_name(members, entry.item.producer))
    options = ''.join(f'<option value="{value}">{label}</option>' for value, label in REPEAT_CHOICES)
    attributes = f' data-revision="{the_list.schedule_revision(entry.item.schedule)}"'
    words = ""
    if isinstance(schedule, (UpcomingSeriesRun, ExhaustedSeries)):
        series = schedule.series
        first = series.first.start
        origin = first.strftime("%Y-%m-%dT%H:%M")
        attributes += f' data-rule="{html.escape(series.rule.rrule, quote=True)}" data-repeat-start="{origin}"'
        attributes += f' data-repeat-text="{html.escape(series.rule.describe(first), quote=True)}"'
        if isinstance(first.tzinfo, ZoneInfo):
            attributes += f' data-repeat-zone="{html.escape(first.tzinfo.key, quote=True)}"'
        else:
            offset = first.utcoffset()
            assert offset is not None
            attributes += f' data-repeat-offset="{offset.total_seconds():g}"'
        words = series.first.words
    if isinstance(schedule, UpcomingSeriesRun):
        attributes += f' data-run="{schedule.selected.number}"'
        if schedule.series.finished_runs:
            attributes += ' data-following'
        schedule = schedule.selected.run
    if isinstance(schedule, the_list.ScheduledRun):
        start = schedule.start.astimezone(zone).strftime("%Y-%m-%dT%H:%M")
        attributes += f' data-start="{start}"'
        words = schedule.words
    return (f'<div class="list-schedule-fields" data-schedule-fields{attributes}>'
            + f'<label for="schedule-words-{key}">At that time, do this</label>'
            + f'<textarea id="schedule-words-{key}" rows="3" maxlength="10000" data-schedule-words {pasted_image.ATTRIBUTE}>'
            + html.escape(words) + '</textarea>'
            + f'<small>Goes to {owner}, the owner. A copy goes to {producer}, the producer.</small>'
            + f'<label data-repeat-field for="repeat-{key}" hidden>Repeat</label>'
            + f'<select id="repeat-{key}" data-repeat hidden>{options}</select>'
            + '<button type="button" data-edit-custom hidden>Edit custom repeat</button>'
            + '<p role="status" data-schedule-status></p></div>')


def top_button(mark: TopPriorityMark) -> str:
    """Render the priority button of an item panel."""
    if mark is TopPriorityMark.TOP_ITEM:
        return '<button name="action" value="clear-top">Clear top priority</button>'
    return '<button name="action" value="top">Make top priority</button>' if mark is TopPriorityMark.MAKE_TOP else ''


class SuggestedAction(StrEnum):
    WORKS = "works"
    MARK_READ = "read"
    NONE = ""


def suggested_action(state: the_list.ItemState, *, works_shown: bool, unread: bool) -> SuggestedAction:
    """Choose the action to highlight on an open item."""
    if state is the_list.ItemState.DELIVERED and works_shown:
        return SuggestedAction.WORKS
    if unread and state is not the_list.ItemState.CLOSED:
        return SuggestedAction.MARK_READ
    return SuggestedAction.NONE


def mark_read_button(suggestion: SuggestedAction, *, tooltip: str = '') -> str:
    highlight = 'data-suggested ' if suggestion is SuggestedAction.MARK_READ else ''
    return f'<button {tooltip}{highlight}name="action" value="read">Mark read</button>'


def repair_buttons(entry: ListRecord, members: staff.StaffSnapshot, *, repaired: bool,
                   suggested: bool = False) -> str:
    works = (page_frame.verdict_button(page_frame.VerdictItemType.LIST_REPAIR, page_frame.VerdictAction.WORKS,
                                      receiver=page_frame.SendWithoutName.SAVE_ONLY, suggested=suggested)
             if repaired else '')
    receivers = " and ".join(dict.fromkeys((owner_name(members, entry.item.owner),
                                          owner_name(members, entry.item.producer))))
    not_fixed = page_frame.verdict_button(page_frame.VerdictItemType.LIST_REPAIR, page_frame.VerdictAction.NOT_FIXED,
                                         receiver=page_frame.SendTo(receivers))
    return f'<div class="list-actions list-repair-actions"{"" if repaired else " hidden"}>{works}{not_fixed}</div>'


MARK_READ_CLOSES_QUESTION = "Mark read closes this question."
WORK_ITEM_ACTION_PREFIX = "work-item-"
WORK_ITEM_LINES: dict[the_list.WorkItemKind, str] = {
    the_list.WorkItemKind.BUG: "Something is wrong; fix it.",
    the_list.WorkItemKind.ENHANCEMENT: "Make something better.",
    the_list.WorkItemKind.INVESTIGATION: "Find out and report.",
    the_list.WorkItemKind.PROPOSAL: "Suggest a plan to approve.",
    the_list.WorkItemKind.EFFICIENCY: "Make it faster or cheaper.",
}


def work_item_action(kind: the_list.WorkItemKind) -> str:
    return WORK_ITEM_ACTION_PREFIX + kind.value.lower()


def work_item_kind(action: str) -> the_list.WorkItemKind | None:
    return next((kind for kind in the_list.WorkItemKind if work_item_action(kind) == action), None)


def work_item_menu(number: int) -> str:
    """Offer each work kind for an answered question item."""
    choices = ''.join(f'<button role="menuitem" name="action" value="{work_item_action(kind)}">'
                      + f'<b>{kind.value}</b><span>{html.escape(line)}</span></button>'
                      for kind, line in WORK_ITEM_LINES.items())
    return ('<div class="work-item-menu" data-work-item-menu>'
            + '<button type="button" aria-haspopup="menu" aria-expanded="false" data-work-item-toggle>'
            + 'Make it a work item ▾</button><div role="menu" hidden>'
            + f'<p>Item {number} keeps its number and your words.</p>{choices}</div></div>')
FEEDBACK_FORM = '<form method="post" data-feedback-form onsubmit="return false"'


def feedback_form(entry: ListRecord, secret: str, *, members: staff.StaffSnapshot, parking_label: str,
                  schedule: DisplayedSchedule, today: datetime, routing: the_list.ListQuestionRouting,
                  unread_answers: frozenset[the_list.UnreadAnswerId],
                  mark: TopPriorityMark = TopPriorityMark.HIDDEN, change_read: str = '',
                  signatures: ListSignatures | None = None) -> str:
    question = the_list.question_item(entry.item) is not the_list.NoQuestionItem.ORDINARY
    unread = (bool(change_read or unread_answers) or the_list.ItemMark.NEW_ANSWER in entry.item.marks
              or isinstance(entry.item.unread_at, datetime))
    if question and entry.item.state is the_list.ItemState.ANSWERED:
        suggestion = suggested_action(entry.item.state, works_shown=False, unread=unread)
        owner = entry.item.owner
        receiver = html.escape(owner_name(members, owner), quote=True)
        field = "words-" + entry.key.replace("/", "-")
        route = (None if isinstance(owner, the_list.UnassignedOwner)
                 else routing.followup_receiver(entry.keeper, entry.item.producer))
        ask = (page_frame.send_button(review_page.ASK_FOLLOW_UP_LABEL, page_frame.SendTo(route.name),
                                      'name="action" value="question" disabled') if route is not None else '')
        signature = route.signature if route is not None else the_list.ListQuestionRoute.CURRENT
        tooltip = (f'aria-description="{MARK_READ_CLOSES_QUESTION}" '
                   if entry.item.question_kind is the_list.QuestionItemKind.FROM_NATE else "")
        return (FEEDBACK_FORM + f' data-question-read data-read-receiver="{receiver}">'
                + signed_form_fields(entry, secret, ask_signature=signature, change_read=change_read, signatures=signatures)
                + '<input type="hidden" name="until" value="">'
                + review_page.words_field(field, "words", 4, maxlength=10000).replace('<textarea', '<div class="list-composer"><textarea', 1)
                + '<div class="list-composer-bar"><div class="list-tell"><span role="status" data-send-status hidden></span>'
                + ask + mark_read_button(suggestion, tooltip=tooltip)
                + work_item_menu(entry.item.number) + '</div></div></div></form>')
    can_read = (the_list.question_can_mark_read(entry.item, unread_answers, shown_linked_answer=bool(change_read))
                if question else unread)
    has_report = isinstance(entry.item.report, the_list.ListReport)
    works_shown = has_report and entry.item.state is the_list.ItemState.DELIVERED
    suggestion = suggested_action(entry.item.state, works_shown=works_shown, unread=unread and can_read)
    read = mark_read_button(suggestion) if can_read else ''
    top = top_button(mark)
    key = html.escape(entry.key.replace('/', '-'), quote=True)
    scheduled = not isinstance(schedule, the_list.NoSchedule)
    label = html.escape(schedule_label(schedule, today))
    parked = '' if parking_label or scheduled else ' hidden'
    note = label if scheduled else ('Parked until ' + parking_label if parking_label else '')
    picker_label = "Edit schedule" if scheduled else "Park"
    start_now = ('<button name="action" value="start-now">Start now</button>'
                 if isinstance(schedule, (the_list.ScheduledRun, UpcomingSeriesRun)) else '')
    zone = user_zone()
    schedule_editor = ('' if question else '<template data-schedule-template>'
                       + schedule_fields(entry, schedule, members, key, zone) + '</template>')
    recipient_name = owner_name(members, feedback_recipient(entry.item))
    words_label = html.escape(f"Your words for {recipient_name} about this item", quote=True)
    remove = ('<button name="action" value="remove">Close item</button>'
              if entry.item.question_kind is the_list.NoQuestionItem.ORDINARY else '')
    repair = ''
    if has_report:
        if works_shown:
            words_label = "Your words about this repair"
        repair = repair_buttons(entry, members, repaired=works_shown, suggested=suggestion is SuggestedAction.WORKS)
    ask = ''
    ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
    if not scheduled:
        route = routing.receiver(entry.keeper, entry.item.producer)
        ask_signature = route.signature
        split = entry.item.question_kind is not the_list.NoQuestionItem.ORDINARY and route.name != recipient_name
        if split:
            words_label = "Your words"
        ask = page_frame.send_button("Ask" if split else "Ask question", page_frame.SendTo(route.name),
                                     'name="action" value="question" disabled', show_receiver=split)
    producer = members.by_id(entry.item.producer) if mark is TopPriorityMark.TOP_ITEM else None
    priority = producer.top_item if producer is not None else staff.NoTopItem()
    revision = priority.revision if isinstance(priority, staff.TopItem) else NoSignedPriority.ABSENT
    hidden = signed_form_fields(entry, secret, ask_signature=ask_signature, priority=revision, change_read=change_read,
                                signatures=signatures)
    tell = page_frame.send_button("Tell", page_frame.SendTo(recipient_name),
                                  'name="action" value="tell" disabled', show_receiver=True)
    studio_question = ' data-studio-question' if entry.item.question_kind is not the_list.NoQuestionItem.ORDINARY else ''
    # List 1088: the text box and every button of the item are one box; the buttons sit in its bottom bar.
    return (FEEDBACK_FORM + studio_question + '>' + hidden + '<div class="list-composer">'
            + f'<textarea name="words" id="words-{key}" rows="4" maxlength="10000" {pasted_image.ATTRIBUTE} '
            + f'placeholder="{words_label}" aria-label="{words_label}"></textarea>'
            + '<div class="list-composer-bar"><div class="list-actions">' + remove + read + top
            + f'<div class="list-parking-actions"><p data-parked-detail{parked}>{note}</p>{start_now}'
            + f'<button name="action" value="unpark" id="unpark-{key}"{parked}>Unpark</button>'
            + f'<div class="list-park"{" data-park-only" if question else ""}>' + record_table.park_control(
                picker_label, field="until", action="action", value="park", identity="park-" + key, allow_delivery=True)
            + '</div></div></div>'
            + '<div class="list-tell"><span role="status" data-send-status hidden></span>'
            + ask + tell + '</div></div></div>' + repair + schedule_editor + '</form>')


def review_card_link(key: str, label: str) -> str:
    url = html.escape(review_page.card_url(key), quote=True)
    return f'<a href="{url}" data-list-review-card="" aria-haspopup="dialog">{html.escape(label)}</a>'


def review_summary(item: the_list.ListItem, reviews: Mapping[str, review_items.ReviewItem], today: datetime, *,
                   change_keys: frozenset[str] = NO_CHANGE_KEYS) -> str:
    """Describe the current turn for the linked reviews without storing their states."""
    keys = tuple(key for key in linked_review_keys(item) if key not in change_keys)
    if not keys:
        return ""
    linked = [reviews[identity] for identity in keys if identity in reviews]
    ready = [review for review in linked if review.queue_at(today) is question_path.Queue.NEEDS_ME]
    waiting = [review for review in linked if review.state != review_items.ReviewState.DONE
               and review.queue_at(today) is not question_path.Queue.NEEDS_ME]
    if ready:
        kind = "change" if all(review.type == review_items.ReviewType.CHANGE for review in ready) else "review"
        text = footer_counts.plural(len(ready), kind) + " for you"
    elif waiting:
        text = footer_counts.plural(len(waiting), "review") + " waiting on others"
    elif any(key not in reviews for key in keys):
        text = REVIEW_UNAVAILABLE
    else:
        text = "Reviews done — decide: close, keep or park"
    destinations = tuple(review.key for review in linked if review.type in review_page.TYPES)
    return review_card_link(destinations[0], text) if len(destinations) == 1 else text


def review_card(identity: str, reviews: Mapping[str, review_items.ReviewItem]) -> str:
    """Link the shown ID only when the Review page contains its card type."""
    if identity not in reviews:
        return html.escape(identity)
    review = reviews[identity]
    if review.type not in review_page.TYPES:
        return html.escape(review.id)
    return review_card_link(review.key, review.id)


NO_FAILED_QUESTIONS: frozenset[str] = frozenset()


def waiting_note(entry: ListRecord, names: staff_names.StaffNames, *, hidden: bool = False) -> str:
    item = entry.item
    notes: dict[str, str] = {}
    for question in item.questions:
        if question.answer is not None:
            continue
        recipient = question.recipient_id(entry.keeper)
        recipient_name = owner_name(names.members, recipient)
        note = f"{recipient_name} will answer."
        shown = f"{names.html(recipient, recipient_name)} will answer."
        if isinstance(question.recipient, question_record.KeeperForUnavailableProducer):
            producer = question.recipient.producer
            producer_name = owner_name(names.members, producer)
            note = f"{producer_name} is not live, so {note}"
            shown = f"{names.html(producer, producer_name)} is not live, so {shown}"
        _ = notes.setdefault(note, shown)
    text = " ".join(notes.values()) or f"{names.html(item.producer, owner_name(names.members, item.producer))} will answer."
    return f'<p data-waiting-note{" hidden" if hidden else ""}>{text}</p>'


def closed_note(item: the_list.ListItem, names: staff_names.StaffNames, zone: tzinfo | None) -> str:
    """List 1149: an open Closed item says who closed it and when, in the place of the buttons of an open item."""
    close = next((change for change in reversed(item.log)
                  if isinstance(change.what, the_list.FieldChange) and change.what.action == "Closed"), None)
    moment = item.closed if isinstance(item.closed, datetime) else close.time if close else None
    text = "This item is closed."
    if close and moment:
        name = ("nate" if close.source in the_list.PAGE_SOURCES
                else names.html(close.source, owner_name(names.members, staff.StaffId(close.source))))
        local = moment.astimezone(zone)
        text += f" {name} closed it on {local:%b} {local.day} at {local:%H:%M %Z}."
    return f'<p data-closed-note>{text}</p>'


def producer_answering_note(names: staff_names.StaffNames) -> str:
    label = names.role_label("producer", FIELD_LABELS["producer"])
    return f'<small data-open-question-note>{label} answering</small>'


def question_time_html(stamp: str, today: datetime) -> str:
    return time_html(datetime.fromisoformat(stamp), today)


def panel_questions(item: the_list.ListItem, today: datetime, unread_answers: frozenset[the_list.UnreadAnswerId],
                    failed: frozenset[str] = NO_FAILED_QUESTIONS, *, answer_links: AnswerLinks | None = None) -> str:
    sections: list[str] = []
    for question in item.questions:
        answer = question.answer
        identity = html.escape(question.question_id)
        unread = question.question_id in unread_answers
        if answer is not None and not unread and item.question_kind is the_list.NoQuestionItem.ORDINARY:
            continue
        pending = answer is None and question.question_id not in failed
        waiting = " — waiting for an answer" if pending else ""
        body = (f'<section class="page-question" data-question="{identity}"><h3>Question {identity}{waiting}</h3>'
                + question_time_html(question.asked_at, today) + f'<p>{item_text_html(question.words)}</p>')
        if answer is not None:
            marker = ' <span class="question-unread">Unread</span>' if unread else ''
            body += (f'<h3>Answer{marker}</h3>'
                     + question_time_html(answer.answered_at, today) + answer_html(answer.text, answer_links))
        sections.append(body + '</section>')
    return ''.join(sections)


@dataclass(frozen=True)
class AnswerLinks:
    """Item 1021: the folder of the shown item and its links, so an answer can link the new item that it names."""

    keeper: staff.StaffId
    links: ListLinks


def answer_html(text: str, answer_links: AnswerLinks | None) -> str:
    """Show the answer, then each new item that it names as a link with its title."""
    numbers = new_item_answer.numbers(text)
    if not numbers or answer_links is None:
        return f'<p>{item_text_html(text)}</p>'
    keeper, links = answer_links.keeper, answer_links.links
    return (f'<p>{item_text_html(new_item_answer.body(text))}</p>'
            + ''.join(f'<p data-new-item="{number}">New item: {list_item_link(keeper, number, links.read(number))}</p>'
                      for number in numbers))


def from_question_html(entry: ListRecord, links: ListLinks, today: datetime, names: staff_names.StaffNames) -> str:
    """Item 1021: link a new item back to the question whose answer names it."""
    source = links.sources.get(entry.item.number)
    if source is None:
        return ''
    answerer = source.answerer
    who = (html.escape(answerer.name) if isinstance(answerer, list_exchange.RecordedAnswerer)
           else names.html(answerer, owner_name(names.members, answerer)))
    when = ', ' + time_html(source.answered, today) if isinstance(source.answered, datetime) else ''
    return ('<section class="list-field-from-question" data-from-question><h3>From question</h3><p>'
            + list_item_link(entry.keeper, source.number, links.read(source.number), source.question)
            + f' · answered by {who}{when}</p></section>')


@dataclass(frozen=True)
class QuestionCard:
    """Item 1087: one question card, the time of its newest part, and its log rows when the log holds it."""

    markup: str
    time: datetime | None
    waits: bool
    log_rows: tuple[tuple[datetime, str], ...]


def filed_exchange_cards(item: the_list.ListItem, today: datetime, names: staff_names.StaffNames,
                         unread_answers: frozenset[the_list.UnreadAnswerId], *,
                         change_keys: frozenset[str] = NO_CHANGE_KEYS,
                         answer_links: AnswerLinks | None = None) -> list[QuestionCard]:
    returned = {entry.what.identity for entry in item.log if isinstance(entry.what, the_list.ReturnedAnswer)}
    native = item.question_kind is not the_list.NoQuestionItem.ORDINARY
    cards: list[QuestionCard] = []
    open_cards: set[str] = set()
    for exchange in item.filed_exchanges:
        if exchange.source is list_exchange.Source.LIST or exchange.source_key in change_keys:
            continue
        asker = names.html(exchange.asker, owner_name(names.members, staff.StaffId(exchange.asker)))
        asked_at = exchange.asked_at if isinstance(exchange.asked_at, datetime) else None
        asked = time_html(asked_at, today) if asked_at is not None else ""
        question = item_text_html(exchange.question)
        body = f'<h3>Question from {asker}{" · " + asked if asked else ""}</h3><p>{question}</p>'
        row_key = html.escape(f"{exchange.source_key}-{exchange.exchange_id}", quote=True)
        rows: list[tuple[datetime, str]] = []
        if asked_at is not None:
            rows.append((asked_at, log_row(f"{row_key}-asked", asked_at, f" <small>— {asker}</small>"
                                           + item_text_html(exchange.question, paragraphs=True), today,
                                           question="Question")))
        answer = exchange.answer
        if (item.state is not the_list.ItemState.CLOSED and answer is list_exchange.QuestionWithoutAnswer.OPEN
                and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE):
            if exchange.source_key in open_cards:
                continue
            open_cards.add(exchange.source_key)
            key = html.escape(exchange.source_key, quote=True)
            cards.append(QuestionCard(f'<section class="page-question" data-studio-question-card="{key}">'
                                      + body + '<p role="status" data-send-status hidden></p></section>',
                                      asked_at, True, tuple(rows)))
            continue
        identity = the_list.ReturnedAnswerId(exchange.source_key, exchange.exchange_id)
        answer_key = ''
        newest = asked_at
        if isinstance(answer, list_exchange.ExchangeAnswer) and (native or identity not in returned):
            key = html.escape(json.dumps((identity.source_key, identity.exchange_id)), quote=True)
            answer_key = f' data-filed-answer="{key}"'
            actor = exchange.answerer
            answerer = html.escape(actor.name) if isinstance(actor, list_exchange.RecordedAnswerer) else names.html(actor, owner_name(names.members, staff.StaffId(actor)))
            answered_at = answer.time if isinstance(answer.time, datetime) else None
            answered = " · " + time_html(answered_at, today) if answered_at is not None else ""
            unread = (' <span class="question-unread">Unread</span>'
                      if item.state is not the_list.ItemState.CLOSED
                      and (identity in unread_answers if native else answer.read is list_exchange.AnswerRead.UNREAD)
                      else "")
            body += f'<h3>Answer from {answerer}{unread}{answered}</h3>' + answer_html(answer.text, answer_links)
            if answered_at is not None:
                newest = answered_at if newest is None else max(newest, answered_at)
                rows.append((answered_at, log_row(f"{row_key}-answered", answered_at, f" <small>— {answerer}</small>"
                                                  + item_text_html(answer.text, paragraphs=True), today,
                                                  question="Answer")))
        cards.append(QuestionCard(f'<section class="page-question"{answer_key}>' + body + '</section>',
                                  newest, False, tuple(rows)))
    return cards


def shown_question_cards(cards: list[QuestionCard]) -> tuple[list[QuestionCard], list[tuple[datetime, str]]]:
    """Item 1087: show the newest question and each question that waits for nate; the log holds the others."""
    if not cards:
        return [], []
    newest = max(range(len(cards)), key=lambda index: (cards[index].time is not None, cards[index].time or datetime.min.replace(tzinfo=UTC), index))
    shown = [card for index, card in enumerate(cards) if index == newest or card.waits]
    logged = [row for index, card in enumerate(cards) if not (index == newest or card.waits) for row in card.log_rows]
    return shown, logged


ASK_HEADINGS = {the_list.AskKind.GO: "Needs your go", the_list.AskKind.APPROVAL: "Needs your approval"}
ASK_BUTTONS = {the_list.AskKind.GO: "Go", the_list.AskKind.APPROVAL: "Approved"}
ASK_NOTES = {the_list.AskKind.GO: "Pressing Go sends your go to {agent}.",
             the_list.AskKind.APPROVAL: "Pressing Approved sends your approval to {agent}."}
UNIT_ROLES = {"direct": ("a", "unit director"), "merge": ("the", "merge director"), "style": ("the", "style director")}
KIND_ROLES = {"unit": "unit director", "session": "standalone session"}


def staff_role_html(member: staff.StaffRow, names: staff_names.StaffNames) -> str:
    """Show the staff role and parent in the Go box."""
    if member.kind == "producer" and member.name == "morty":
        return "the " + names.role_label("producer", "List producer")
    article, role = (UNIT_ROLES[member.unit_type.value] if isinstance(member.unit_type, staff.UnitDetails)
                     else ("a", KIND_ROLES.get(member.kind, member.kind)))
    parent = names.members.by_id(member.parent.id) if isinstance(member.parent, staff.ReportsTo) else None
    return article + " " + names.role_label(role, role) + (" of " + names.html(parent.id, parent.name) if parent is not None else "")


def go_sent_html(ask: the_list.Ask, names: staff_names.StaffNames) -> str:
    """Say where a given Go went until its target starts; the log then shows the start and the result."""
    agent = names.html(ask.target, owner_name(names.members, ask.target))
    return (f'<p class="list-go-sent" data-go-sent="{html.escape(ask.ask_id, quote=True)}" role="status">'
            + f'<b>Go sent to</b> {agent}. This log shows when {agent} starts and when it is done.</p>')


def ask_boxes(entry: ListRecord, secret: str, names: staff_names.StaffNames,
              signatures: ListSignatures | None = None) -> str:
    """Show one box with a Go or Approved button for each open ask, and where each given Go went."""
    boxes = [go_sent_html(ask, names) for ask in entry.item.asks
             if ask.kind is the_list.AskKind.GO and ask.state is the_list.GoState.GIVEN]
    row_id = entry.key.replace("/", "-")
    for ask in the_list.answerable_asks(entry.item, names.members):
        member = names.members.by_id(ask.target)
        assert member is not None
        box_id = html.escape(f"ask-{row_id}-{ask.ask_id}", quote=True)
        token = signed_token(secret, entry.keeper, entry.item.id, go_ledger.token_prefix(ask.ask_id))
        if signatures is not None:
            signatures["go"][ask.ask_id] = token
        boxes.append(
            f'<section class="list-ask" data-ask="{ask.ask_id}" aria-labelledby="{box_id}">'
            + f'<h3 id="{box_id}">{ASK_HEADINGS[ask.kind]}</h3>'
            + f'<dl><dt>What</dt><dd>{item_text_html(ask.what)}</dd>'
            + f'<dt>Who needs it</dt><dd>{names.html(member.id, member.name)}, {staff_role_html(member, names)}</dd>'
            + f'<dt>Why</dt><dd>{item_text_html(ask.why)}</dd></dl>'
            + f'<form method="post" action="{go_ledger.GO_PATH}" data-go-form onsubmit="return false">'
            + f'<button type="submit" aria-describedby="{box_id}-note">{ASK_BUTTONS[ask.kind]}</button>'
            + f'<small id="{box_id}-note">{ASK_NOTES[ask.kind].format(agent=names.html(member.id, member.name))}</small>'
            + '</form>'
            + (f'<template data-go-sent>{go_sent_html(ask, names)}</template>' if ask.kind is the_list.AskKind.GO else '')
            + '</section>')
    return '<div class="list-asks">' + ''.join(boxes) + '</div>' if boxes else ''


def report_state_time(item: the_list.ListItem, today: datetime) -> str:
    if isinstance(item.report, the_list.ListReport) and isinstance(moment := item.state_entered, datetime):
        return 'Since ' + time_html(moment, today)
    return ""


NEXT_STEP_COMMAND_LABEL = "Run this command:"
NEXT_STEP_FENCE = re.compile(
    r"(?m)^[ \t]*(?P<marker>(?P<char>`|~)(?P=char){2,})[^\n]*\n"
    + r"(?:(?P<body>[\s\S]*?)^[ \t]*(?P=marker)(?P=char)*[ \t]*(?=\n|$)|[\s\S]*\Z)"
)


class ListProgress(NamedTuple):
    latest_status: str
    status_time: the_list.Timestamp
    next_step: str
    repair_producer_html: str
    show_next_step: bool

    def next_step_html(self, *, link_urls: bool = False) -> str:
        if self.repair_producer_html:
            return '<p>' + self.repair_producer_html + ' repairs it again</p>'
        if not self.show_next_step:
            return ""
        original = self.next_step or "Not recorded"
        label = NEXT_STEP_COMMAND_LABEL
        if label not in original:
            return item_text_html(original, paragraphs=True, link_urls=link_urls)
        text = original.replace("\r\n", "\n").replace("\r", "\n")
        fences = list(NEXT_STEP_FENCE.finditer(text))
        paragraphs: list[str] = []
        start = 0
        for blank in change_browser.BLANK_LINE.finditer(text):
            if any(fence.start() <= blank.start() < fence.end() for fence in fences):
                continue
            paragraphs.append(text[start:blank.start()])
            start = blank.end()
        if paragraphs and paragraphs[-1] == label and label not in paragraphs[:-1]:
            command = text[start:]
            fence = next((fence for fence in fences if fence.start() >= start), None)
            if fence is not None:
                body = fence["body"]
                command = (body.removesuffix("\n") if body is not None and fence.span() == (start, len(text))
                           else "")
            elif (block := page_frame.CODE_BLOCK.fullmatch(command)) and block[2] is not None:
                command = block[2]
            if command.strip():
                prose = item_text_html(text[:start], paragraphs=True, link_urls=link_urls)
                code = page_frame.copy_code_block(command)
                return prose + '<div class="list-command">' + code + '</div>'
        return item_text_html(original, paragraphs=True, link_urls=link_urls)


def item_progress(item: the_list.ListItem, names: staff_names.StaffNames, schedule: DisplayedSchedule) -> ListProgress:
    latest_status, status_time = item.latest_status, item.latest_status_time
    _, next_step = displayed_work(item, schedule)
    repair_producer_html = ""
    show_next_step = True
    if isinstance(item.report, the_list.ListReport):
        use_repair_status = True
        use_repair_step = item.state is the_list.ItemState.WORKING and not next_step
        for entry in reversed(item.log):
            event = entry.what
            if isinstance(event, the_list.PageFeedback) and event.action is the_list.ReportVerdict.NOT_FIXED:
                if use_repair_status:
                    latest_status = "Not fixed: " + event.words if event.words else "Not fixed"
                    status_time = entry.time
                if use_repair_step:
                    producer = owner_name(names.members, item.producer)
                    next_step = producer + " repairs it again"
                    repair_producer_html = names.html(item.producer, producer)
                break
            if isinstance(event, the_list.FieldChange):
                use_repair_status = use_repair_status and "latest_status" not in event.fields
                use_repair_step = use_repair_step and "state" not in event.fields and "next_step" not in event.fields
            if not (use_repair_status or use_repair_step):
                break
        if item.state is the_list.ItemState.DELIVERED and not awaits_check(item) and item.next_step != the_list.NOTHING_OPEN:
            next_step = ""
            show_next_step = False
    return ListProgress(latest_status, status_time, next_step, repair_producer_html, show_next_step)


class ItemLinkSource(NamedTuple):
    time: datetime
    field: str
    text: str


def field_link_text(fields: Mapping[str, object]) -> Iterable[tuple[str, str]]:
    for field, value in fields.items():
        if isinstance(value, str):
            if "://" in value:
                yield FIELD_LABELS[field], value
        elif isinstance(value, (the_list.CheckCondition, the_list.EtaDescription)):
            if "://" in value.text:
                yield FIELD_LABELS[field], value.text
        elif isinstance(value, the_list.ScheduledRun):
            yield FIELD_LABELS["next_step"], value.words
        elif isinstance(value, the_list.ScheduledSeries):
            yield FIELD_LABELS["next_step"], value.first.words
            for exception in value.exceptions:
                if isinstance(exception.run, the_list.ScheduledRun):
                    yield FIELD_LABELS["next_step"], exception.run.words
        elif field == "blocked_by":
            for dependency in cast(tuple[the_list.ItemDependency, ...], value):
                if "://" in dependency.condition:
                    yield FIELD_LABELS[field], dependency.condition


def log_link_text(content: the_list.LogContent) -> Iterable[tuple[str, str]]:
    if isinstance(content, the_list.FieldChange):
        yield from field_link_text(content.fields)
    elif isinstance(content, the_list.PageFeedback) and content.can_deliver():
        yield "Feedback", content.words
    elif isinstance(content, the_list.QuestionClosed):
        yield "Question", content.question.words
    elif isinstance(content, the_list.ReturnedAnswer):
        yield "Answer", content.words
    elif isinstance(content, (the_list.AskOpened, the_list.GoGiven, the_list.GoNotDelivered)):
        yield "What", content.ask.what
        yield "Why", content.ask.why
    elif isinstance(content, str):
        yield "Note", content


def item_link_sources(item: the_list.ListItem, log: ItemLog, displayed_next_step: str) -> Iterable[ItemLinkSource]:
    for change in log.url_candidates:
        content = change.what
        for field, text in log_link_text(content):
            if "://" in text:
                source_time = (datetime.fromisoformat(content.question.asked_at).astimezone(UTC)
                               if isinstance(content, the_list.QuestionClosed) else change.time)
                yield ItemLinkSource(source_time, field, text)
    for question in item.questions:
        if "://" in question.words:
            asked = datetime.fromisoformat(question.asked_at).astimezone(UTC)
            yield ItemLinkSource(asked, "Question", question.words)
        if question.answer is not None and "://" in question.answer.text:
            answered = datetime.fromisoformat(question.answer.answered_at).astimezone(UTC)
            yield ItemLinkSource(answered, "Answer", question.answer.text)
    for ask in item.asks:
        if "://" in ask.what:
            yield ItemLinkSource(ask.opened, "What", ask.what)
        if "://" in ask.why:
            yield ItemLinkSource(ask.opened, "Why", ask.why)
    fields = {"title": item.title, "blocked_by": item.blocked_by, "next_check": item.next_check, "eta": item.eta,
              "next_step": item.next_step, "latest_status": item.latest_status, "evidence": item.evidence,
              "done_when": item.done_when, "closing_words": item.closing_words}
    updated = item.updated if isinstance(item.updated, datetime) else datetime.max.replace(tzinfo=UTC)
    for field, text in field_link_text(fields):
        yield ItemLinkSource(updated, field, text)
    if displayed_next_step != item.next_step and "://" in displayed_next_step:
        yield ItemLinkSource(updated, FIELD_LABELS["next_step"], displayed_next_step)


def console_item_label(address: SplitResult) -> str:
    path = address.path.removesuffix(".html")
    if path.endswith("/console/review"):
        return "Review item"
    if path.endswith(("/console/images", "/console/list", "/console/studio")):
        fragment = parse_qs(address.fragment)
        if path.endswith("/console/images") and fragment.get("image"):
            return "Mockups page"
        if path.endswith(("/console/list", "/console/studio")):
            item = re.fullmatch(r"(?:[^/]+/)?L?([0-9]+)", fragment.get("item", [""])[0])
            if item:
                return f"List item {item[1]}"
    return ""


def item_url_label(address: SplitResult) -> str:
    destination = address
    if address.path.rstrip("/").endswith(("/console", "/console/console.html", "/console/index.html")):
        query = parse_qs(address.query)
        page = query.get("page", [""])[0]
        place = query.get(console.PLACE_PREFIX + page, [""])[0]
        try:
            destination = urlsplit(place)
        except ValueError:
            destination = address
        if page == "review" and not place:
            return "Review item"
    return console_item_label(destination) or address.netloc.rsplit("@", 1)[-1] + address.path


def item_links_html(entry: ListRecord, log: ItemLog, displayed_next_step: str) -> str:
    item = entry.item
    blockers = [
        f'<li><a data-record-jump href="{html.escape(item_link(entry.keeper, link.number))}">#{link.number}</a>'
        + ' — ' + item_text_html(link.condition) + '</li>' for link in item.blocked_by
        if link.condition != the_list.AFTER_CONDITION  # Linked items shows each After link.
    ]
    links: dict[str, str] = {}
    for source in sorted(item_link_sources(item, log, displayed_next_step), key=lambda source: source.time):
        for match in item_url_matches(source.text):
            url = match.text
            if url in links:
                continue
            links[url] = ('<li>' + item_url_html(url, item_url_label(match.address), "item-link-label")
                          + f'<span class="item-link-field">{source.field}</span>'
                          + f'<span class="item-link-address">{html.escape(url)}</span></li>')
    if not blockers and not links:
        return ""
    return '<section class="item-links"><h3>Links</h3><ul>' + ''.join(blockers) + ''.join(links.values()) + '</ul></section>'


def linked_numbers(item: the_list.ListItem) -> tuple[int, ...]:
    """Give the items that one item links to, Related or After."""
    return tuple(sorted({*item.related_to, *the_list.after_numbers(item)}))


@dataclass(frozen=True)
class ListLinks:
    """The After numbers of one List folder, the answer that names each new item, and a reader for its items."""

    befores: Mapping[int, Sequence[int]]
    read: Callable[[int], the_list.ListItem | None]
    sources: Mapping[int, the_list.NewItemSource]

    @staticmethod
    def of_records(entries: Iterable[ListRecord]) -> dict[Path, ListLinks]:
        """Index the shown rows by folder; a full page has every row in memory."""
        folders: dict[Path, dict[int, the_list.ListItem]] = {}
        sources: dict[Path, dict[int, the_list.NewItemSource]] = {}
        for entry in sorted(entries, key=lambda entry: entry.item.number, reverse=True):
            folder = the_list.list_folder_identity(entry.keeper)
            folders.setdefault(folder, {})[entry.item.number] = entry.item
            sources.setdefault(folder, {}).update(the_list.new_item_sources(entry.keeper, entry.item))
        return {folder: ListLinks({number: befores for number, item in items.items()
                                   if (befores := the_list.after_numbers(item))}, items.get, sources[folder])
                for folder, items in folders.items()}

    @staticmethod
    def loaded(keeper: staff.StaffId) -> ListLinks:
        """Read the links of one folder for a single item; each linked item is read once."""
        read_items: dict[int, the_list.ListItem | None] = {}

        def read(number: int) -> the_list.ListItem | None:
            if number not in read_items:
                try:
                    read_items[number] = the_list.load(keeper, f"L{number}")
                except (OSError, the_list.ListError):
                    read_items[number] = None
            return read_items[number]

        befores, sources = the_list.folder_links(keeper)
        return ListLinks(befores, read, sources)


NO_LINKS = ListLinks({}, lambda _: None, {})
SEQUENCE_NOTE = "Items can run in parallel. The next item starts when all items before it are Delivered."


def waiting_befores(item: the_list.ListItem, links: ListLinks) -> tuple[int, ...]:
    """Give the items before this item that are not done yet."""
    return tuple(number for number in the_list.after_numbers(item)
                 if (before := links.read(number)) is None or not the_list.before_done(before))


def item_names(numbers: Sequence[int]) -> str:
    """Name items in a sentence: "item 1124", or "items 1079 and 1112"."""
    return (f"item {numbers[0]}" if len(numbers) == 1
            else "items " + ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}")


def waits_line_html(numbers: Sequence[int], delay_hours: int = 0) -> str:
    """Name the items that an item still waits for, and the wait after them (List 1126)."""
    if not numbers:
        return ''
    if delay_hours:
        complete = "is complete" if len(numbers) == 1 else "are complete"
        return (f'<small data-list-waits>Starts {delay_words(delay_hours)} after {item_names(numbers)}'
                + f' {complete}</small>')
    return f'<small data-list-waits>Waits for {item_names(numbers)}</small>'


def waits_html(item: the_list.ListItem, links: ListLinks) -> str:
    if the_list.ItemMark.BLOCKED not in item.marks:
        return ''
    return waits_line_html(waiting_befores(item, links), item.start_delay_hours)


def delay_note_html(item: the_list.ListItem) -> str:
    """Name where the start time of an item comes from when the After clock set it (List 1126)."""
    if the_list.follow_scheduled(item) is None or not item.start_delay_hours:
        return ''
    return (f'<small data-start-delay-note>{delay_words(item.start_delay_hours)} after'
            + f' {item_names(the_list.after_numbers(item))}</small>')


def state_with_waits_html(item: the_list.ListItem, links: ListLinks) -> str:
    return item_state_badges(item) + waits_html(item, links)


@dataclass(frozen=True)
class ItemSequence:
    """The steps of the sequence through one item, and the items in it."""

    number: int
    steps: tuple[tuple[int, ...], ...]
    items: Mapping[int, the_list.ListItem]
    waits: Mapping[int, tuple[int, ...]]

    @staticmethod
    def of(item: the_list.ListItem, links: ListLinks) -> ItemSequence:
        steps = the_list.sequence_steps({**links.befores, item.number: the_list.after_numbers(item)}, item.number)
        items = {number: found for step in steps for number in step
                 if (found := item if number == item.number else links.read(number)) is not None}
        return ItemSequence(item.number, steps, items,
                            {number: waiting_befores(found, links) for number, found in items.items()})

    def version(self) -> str:
        return repr((self.steps, tuple((number, item.title, item.state, self.waits[number], item.start_delay_hours)
                                       for number, item in sorted(self.items.items()))))


def sequence_html(entry: ListRecord, sequence: ItemSequence) -> str:
    """Show the steps before and after this item. A step with two or more items runs in parallel."""
    if not sequence.steps:
        return ''

    def step_item(number: int) -> str:
        found = sequence.items.get(number)
        here = number == sequence.number
        if found is None:
            href = html.escape(item_link(entry.keeper, number))
            return (f'<li class="sequence-item"><a data-list-linked-card aria-haspopup="dialog" href="{href}">'
                    + f'#{number} not found</a></li>')
        classes = 'sequence-item' + (' done' if the_list.before_done(found) else '') + (' here' if here else '')
        current = ' aria-current="true"' if here else ''
        you = '<span class="sequence-here">this item</span>' if here else ''
        blocked = the_list.ItemMark.BLOCKED in found.marks
        waits = waits_line_html(sequence.waits[number], found.start_delay_hours) if blocked else ''
        return (f'<li class="{classes}"{current}><span class="sequence-top">'
                + f'<a data-list-linked-card aria-haspopup="dialog" href="{item_card_href(ListRecord(entry.keeper, found))}">'
                + f'#{number}</a>{you}</span><span class="sequence-title" title="{html.escape(found.title, quote=True)}">'
                + f'{html.escape(found.title)}</span>'
                + f'<span class="sequence-state">{item_state_badges(found)}{waits}</span></li>')

    steps: list[str] = []
    for step in sequence.steps:
        items = ''.join(step_item(number) for number in step)
        if len(step) == 1:
            steps.append(f'<li class="sequence-step"><ol>{items}</ol></li>')
        else:
            steps.append('<li class="sequence-step parallel"><span class="sequence-parallel">In parallel</span>'
                         + f'<ol>{items}</ol></li>')
    current = next(index for index, step in enumerate(sequence.steps, start=1) if sequence.number in step)
    return (f'<section class="item-sequence" data-sequence><h3>Sequence <span>· step {current} of '
            + f'{len(sequence.steps)}</span></h3><p class="sequence-note">{SEQUENCE_NOTE}</p>'
            + '<ol class="sequence-line">' + ''.join(steps) + '</ol></section>')


# List 1088: the linked table shows Item, State with "on main" under it, ETA, Order and the Unlink icon.
LINK_TABLE_HEAD = ('<li class="link-head" data-link-head="" aria-hidden="true"><span>Item</span><span>State</span>'
                   + '<span>ETA</span><span>Order</span><span></span></li>')
# Item 1090: the Unlink control is the kill icon of the Builds page.
KILL_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7.86 2h8.28L22 7.86v8.28L16.14 22H7.86L2 16.14V7.86z'
             + 'M15 9l-6 6m0-6 6 6"/></svg>')
# Item 1089: link another item from the table; matches show under the field.
LINK_ADD_ROW = ('<li class="link-add" data-link-add=""><span class="link-add-field">'
                + '<input type="text" data-link-add-input="" placeholder="Link another item: number or words"'
                + ' aria-label="Link another item" autocomplete="off" role="combobox" aria-expanded="false"/>'
                + '<ul class="link-add-matches" data-link-add-matches="" role="listbox" hidden="hidden"></ul></span>'
                + '<select class="link-order" data-link-add-order="" aria-label="Order of the new link">'
                + ''.join(f'<option value="{order.value}">{order.value.capitalize()}</option>' for order in the_list.LinkOrder)
                + '</select><button type="button" data-link-add-submit="">Link</button></li>')
NOT_ON_MAIN = '<span class="link-main not-yet">not yet</span>'
# List 1126: the wait after the items before an item, in hours. The approved mockup sets these choices; Custom takes any.
START_DELAYS = ((0, "At once"), (1, "1 hour later"), (24, "1 day later"), (48, "2 days later"), (168, "1 week later"))
DELAY_UNITS = ((1, "hours"), (24, "days"), (168, "weeks"))
CLOCK_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="10"/>'
              + '<path d="M12 6v6l4 2"/></svg>')


def delay_unit(hours: int) -> int:
    """Give the largest unit, in hours, that holds a wait a whole number of times."""
    return next(size for size, _ in reversed(DELAY_UNITS) if hours % size == 0)


def delay_words(hours: int) -> str:
    """Name a wait in its largest whole unit: "1 hour", "2 days", "1 week"."""
    size = delay_unit(hours)
    count = hours // size
    unit = dict(DELAY_UNITS)[size]
    return f"{count} {unit.removesuffix('s') if count == 1 else unit}"


def start_delay_choice(hours: int) -> str:
    return "At once" if not hours else delay_words(hours) + " later"


def start_delay_html(item: the_list.ListItem) -> str:
    """Show when the item starts after the items before it are complete. Only an item with After links has it."""
    afters = the_list.after_numbers(item)
    if not afters:
        return ''
    hours = item.start_delay_hours
    preset = hours in dict(START_DELAYS)
    options = ''.join(f'<option value="{value}"{' selected="selected"' if value == hours else ""}>{label}</option>'
                      for value, label in START_DELAYS)
    options += f'<option value="custom"{"" if preset else ' selected="selected"'}>Custom</option>'
    size = delay_unit(hours) if hours else 24
    units = ''.join(f'<option value="{value}"{' selected="selected"' if value == size else ""}>{label}</option>'
                    for value, label in DELAY_UNITS)
    complete = "is complete" if len(afters) == 1 else "are complete"
    return (f'<li class="link-wait" data-start-delay="{hours}">' + CLOCK_ICON
            + f'<span>When {item_names(afters)} {complete}, start this item</span>'
            + '<select class="link-order" data-start-delay-choice="" aria-label="Wait before this item starts">'
            + options + '</select>'
            + f'<span class="start-delay-custom" data-start-delay-custom=""{' hidden="hidden"' if preset else ""}>'
            + f'<input type="number" min="1" step="1" inputmode="numeric" value="{hours // size if hours else ""}"'
            + ' data-start-delay-count="" aria-label="Number of the wait"/>'
            + '<select class="link-order" data-start-delay-unit="" aria-label="Unit of the wait">' + units + '</select>'
            + '<span>later</span></span></li>')
NO_ETA = '<span class="link-eta">—</span>'


def linked_eta_html(item: the_list.ListItem, today: datetime) -> str:
    """Show the date that the linked item is due, with the full time as its title; a range shows its end."""
    eta = item.eta
    if isinstance(eta, the_list.EtaRange):
        eta = eta.latest
    if isinstance(eta, datetime):
        local = eta.astimezone(today.tzinfo)
        full = html.escape(short_list_time(eta, today.tzinfo), quote=True)
        return f'<span class="link-eta" title="{full}">{local:%b} {local.day}</span>'
    if isinstance(eta, the_list.EtaDescription):
        text = item_text_html(eta.text)
    else:
        text = html.escape(the_list.eta_text(eta))
    return f'<span class="link-eta">{text}</span>'


def link_order_html(number: int, after: bool) -> str:
    """Let nate choose if this item comes After the linked item or is only Related to it."""
    options = ''.join(f'<option value="{order.value}"{' selected="selected"' if (order is the_list.LinkOrder.AFTER) == after else ""}>'
                      + f'{order.value.capitalize()}</option>' for order in the_list.LinkOrder)
    return (f'<span><select class="link-order{" after" if after else ""}" data-link-order="{number}"'
            + f' aria-label="Order of #{number}">{options}</select></span>')


def linked_items_html(entry: ListRecord, linked_records: Mapping[tuple[Path, int], ListRecord],
                      links: ListLinks, sequence: ItemSequence | None = None) -> str:
    """Show the Sequence through this item, then its Linked items with their Order."""
    rows: list[str] = []
    closed = 0
    today = the_list.now().astimezone(user_zone())
    afters = the_list.after_numbers(entry.item)
    for number in linked_numbers(entry.item):
        linked = linked_records.get((the_list.list_folder_identity(entry.keeper), number))
        is_closed = linked is not None and linked.item.state is the_list.ItemState.CLOSED
        closed += int(is_closed)
        if linked is None:
            href = html.escape(item_link(entry.keeper, number))
            cells = (f'<span class="link-item"><a data-list-linked-card aria-haspopup="dialog" href="{href}">'
                     + f'#{number} not found</a></span><span></span>' + NO_ETA)
        else:
            on_main = the_list.reached_main(linked.item)
            cells = ('<span class="link-item">' + numbered_item_link(linked) + '</span>'
                     + '<span class="link-state">' + state_with_waits_html(linked.item, links)
                     + ('<span class="link-main">✓ on main</span>' if on_main else '') + '</span>'
                     + (NO_ETA if on_main or is_closed else linked_eta_html(linked.item, today)))
        after = number in afters
        attrs = (' data-linked-closed="true"' if is_closed else '') + (' data-link-after="true"' if after else '')
        rows.append(f'<li{attrs}>{cells}{link_order_html(number, after)}<span><button type="button"'
                    + f' data-unlink-item="{number}" aria-label="Unlink #{number}" title="Unlink #{number}">'
                    + KILL_ICON + '</button></span></li>')
    shown_sequence = sequence_html(entry, sequence if sequence is not None else ItemSequence.of(entry.item, links))
    if not rows:
        return shown_sequence
    return (shown_sequence
            + f'<section class="item-links" data-linked-items><h3>Linked items · {closed} of {len(rows)} closed</h3>'
            + f'<ul class="link-table" data-related-to="{json.dumps(entry.item.related_to)}">'
            + LINK_TABLE_HEAD + ''.join(rows) + start_delay_html(entry.item) + LINK_ADD_ROW + '</ul>'
            + '<p data-unlink-error="" role="status" hidden="hidden"></p></section>')


def single_linked_items_html(entry: ListRecord, links: ListLinks | None = None) -> str:
    """Show the links of one item that the page reads alone."""
    return linked_items_html(entry, related_records(entry),
                             ListLinks.loaded(entry.keeper) if links is None else links)


def related_records(entry: ListRecord) -> dict[tuple[Path, int], ListRecord]:
    numbers = linked_numbers(entry.item)
    if not numbers:
        return {}
    folder = the_list.list_folder_identity(entry.keeper)
    found: dict[tuple[Path, int], ListRecord] = {}
    for number in numbers:
        try:
            item = the_list.load(entry.keeper, f"L{number}")
        except (OSError, the_list.ListError):
            continue
        found[folder, number] = ListRecord(entry.keeper, item)
    return found


def related_card_version(entry: ListRecord, linked_records: Mapping[tuple[Path, int], ListRecord],
                         links: ListLinks, sequence: ItemSequence) -> str:
    numbers = linked_numbers(entry.item)
    if not numbers and not sequence.steps:
        return ""
    folder = the_list.list_folder_identity(entry.keeper)
    afters = the_list.after_numbers(entry.item)
    return repr((tuple((number, number in afters, target.item.title, target.item.state, target.item.eta,
                        the_list.reached_main(target.item), waiting_befores(target.item, links),
                        target.item.start_delay_hours)
                       for number in numbers if (target := linked_records.get((folder, number))) is not None),
                 sequence.version(), entry.item.start_delay_hours))


@dataclass(frozen=True)
class ItemChangesSection:
    items: tuple[tuple[review_items.ReviewItem, change_page.LinkedChange], ...] = ()

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(change.key for change, _ in self.items)

    def unread_answers(self) -> dict[str, review_events.ReviewLog]:
        return {change.key: answer for change, _ in self.items
                if (answer := review_page.linked_change_answer(change)) is not None}


def change_answer_revision(answer: review_events.ReviewLog) -> str:
    fields = (answer.time.astimezone(UTC).isoformat(), answer.feedback_request_id, answer.who, answer.words)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def change_read_data(answers: Mapping[str, review_events.ReviewLog]) -> str:
    if not answers:
        return ''
    return json.dumps({key: change_answer_revision(answer) for key, answer in answers.items()}, sort_keys=True, separators=(',', ':'))


def change_read_digest(observed: str) -> str:
    return hashlib.sha256(observed.encode()).hexdigest() if observed else ''


def observed_change_answers(prefix: ListFormRequestPrefix, observed: str) -> dict[str, str]:
    if not secrets.compare_digest(prefix.linked_answers, change_read_digest(observed)):
        raise question_record.AnswerRefused('Use Mark read on the List item.')
    return cast(dict[str, str], json.loads(observed)) if observed else {}


class LinkedAnswerChanged(the_list.ListError):
    """A linked change has an answer the form did not show."""


def prepare_linked_changes_read(root: Path, keeper: staff.StaffId, observed: Mapping[str, str],
                                item: the_list.ListItem) -> Callable[[], frozenset[the_list.ReturnedAnswerId]]:
    """Check every linked answer before marking any of them read."""
    if not item.reviews:
        return frozenset
    members = staff.snapshot()
    changes = item_changes(ListRecord(keeper, item),
                           review_page.read_linked_changes(root, set(item.reviews), members, zone=user_zone()))
    unread = changes.unread_answers()
    if any(observed.get(key) != change_answer_revision(answer) for key, answer in unread.items()):
        raise LinkedAnswerChanged(the_list.NEW_ANSWER_REFUSAL)
    writes: list[tuple[review_items.ChangeSource, Path, datetime]] = []
    for change, _ in changes.items:
        answer = unread.get(change.key)
        if answer is None:
            continue
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        production = source.assignment.production
        if not isinstance(production, Path):
            raise question_record.AnswerRefused('The change has no production document.')
        writes.append((source, production, answer.time))
    def save() -> frozenset[the_list.ReturnedAnswerId]:
        for source, production, stamp in writes:
            change_review.record_review_log(source.path, source.row['#'], 'Marked read', production, event_time=stamp)
        # A retry can see the read in the change log before it sees the List receipt.
        return frozenset(the_list.ReturnedAnswerId(key, revision) for key, revision in observed.items())

    return save


CHANGE_TABLE_HEAD = ('<li class="link-head" data-link-head="" aria-hidden="true"><span>Change</span><span>On main</span>'
                     + '<span>ETA</span><span>Verdict</span><span></span></li>')
CHANGE_CARD_ACTIONS = (('validate', 'Ask showrunner to check'), ('question', 'Ask question'), ('feedback', 'Send feedback'))


def change_verdict_cell(state: review_items.ReviewState, verdict: str, open_actions: bool) -> str:
    if state is review_items.ReviewState.DONE and verdict == 'works':
        return ('<span class="change-verdict works" role="img" aria-label="Works" title="Works">'
                + change_icon('thumbs-up') + '</span>')
    if state is review_items.ReviewState.DONE and verdict == 'not works':
        return ('<span class="change-verdict not-works" role="img" aria-label="Does not work" title="Does not work">'
                + change_icon('thumbs-down') + '</span>')
    if state is review_items.ReviewState.VALIDATING:
        return ('<span class="change-verdict change-check-pending" role="img" aria-label="Showrunner check pending" '
                + 'title="Showrunner check pending">' + change_icon('search-check') + '</span>')
    return '<span class="change-verdict">' + ('Waiting for you' if open_actions else '—') + '</span>'


def render_item_changes(item: the_list.ListItem, changes: ItemChangesSection, browser: change_page.ReviewBrowser | None,
                        unread: Mapping[str, review_events.ReviewLog], members: staff.StaffSnapshot) -> str:
    if not changes.items:
        return ''
    rows: list[str] = []
    closed = 0
    for change, target in changes.items:
        result = linked_validation_result(item, change)
        key = html.escape(change.key, quote=True)
        identity = f'{target.keeper}-{target.item}-{change.key}'
        verdict = review_page.linked_change_verdict(change)
        state = review_page.linked_change_state(change)
        works = state is review_items.ReviewState.DONE and verdict == 'works'
        closed += works
        marker = question_path.NEW_ANSWER_HTML if change.key in unread else ''
        actions = review_page.linked_change_actions(change) if browser is not None else ()
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        shown_id = html.escape(source.row.get('#', ''))
        on_main = ('<span class="link-main">on main</span>' if source.row.get('Merged', '').strip()
                   else NOT_ON_MAIN) + NO_ETA
        fault_receiver = change_browser.receiver_field(change_browser.receiver_names(members, target.fault_recipients))
        receiver = page_frame.SendTo(fault_receiver) if fault_receiver else page_frame.SendWithoutName.UNAVAILABLE
        open_change = bool(actions) and state is not review_items.ReviewState.DONE
        buttons = ''.join(
            page_frame.verdict_button(page_frame.VerdictItemType.CHANGE, action, selected=verdict == action,
                                      receiver=receiver if action is page_frame.VerdictAction.NOT_FIXED
                                      else page_frame.SendWithoutName.UNAVAILABLE,
                                      quick_id=f'change-{identity}-{icon}', disabled=action not in actions)
            for action, icon in ((page_frame.VerdictAction.WORKS, 'thumbs-up'),
                                 (page_frame.VerdictAction.NOT_FIXED, 'thumbs-down')))
        buttons += ''.join(
            f'<button type="button" data-change-open="{action}"' + (' disabled' if action not in actions else '')
            + f'>{label}</button>' for action, label in CHANGE_CARD_ACTIONS)
        fields = (html.escape(json.dumps(review_page.linked_change_fields(change, target, browser)), quote=True)
                  if browser is not None else '')
        title_class = ' class="change-closed"' if works else ''
        done_attr = ' data-change-done=""' if state is review_items.ReviewState.DONE else ''
        summary_id = html.escape(f'change-{identity}', quote=True)
        rows.append(f'<li data-studio-change="{key}"{done_attr}><details><summary id="{summary_id}">'
                    + f'<span class="list-chevron" aria-hidden="true">›</span><span{title_class}>'
                    + (f'<span class="change-id">{shown_id}</span> ' if shown_id else '')
                    + html.escape(change.title) + '</span>' + marker
                    + '</summary></details>' + on_main + change_verdict_cell(state, verdict, open_change)
                    + '<span></span><div data-change-card></div>'
                    + f'<form hidden data-change-quick="{fields}"></form>'
                    + f'<div class="change-verdicts"{"" if actions else " hidden"}>' + buttons + '</div>'
                    + '<span class="change-notice" role="status" data-change-notice hidden></span>'
                    + result + '</li>')
    body = '<ul class="link-table change-table">' + CHANGE_TABLE_HEAD + ''.join(rows) + '</ul>'
    revision = hashlib.sha256(body.encode()).hexdigest()[:16]
    return (f'<section class="list-changes" data-changes-revision="{revision}">'
            + f'<h3>Changes · {closed} of {len(rows)} closed</h3>' + body + '</section>')


CHANGE_ICONS = {
    'thumbs-up': ('<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/>'),
    'thumbs-down': ('<path d="M7 2v12"/><path d="M15 18.12 14 14h5.83a2 2 0 0 0 1.92-2.56l-2.33-8A2 2 0 0 0 17.5 2H4a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2.76a2 2 0 0 1 1.79 1.11L12 22a3.13 3.13 0 0 0 3-3.88Z"/>'),
    'search-check': '<path d="m8 11 2 2 4-4"/><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
}


def change_icon(icon: str) -> str:
    return ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
            + CHANGE_ICONS[icon] + '</svg>')


def item_changes(entry: ListRecord, changes: ReviewRecords) -> ItemChangesSection:
    return ItemChangesSection(tuple(
        (change, target) for key in entry.item.reviews if (change := changes.get(key)) is not None
        if (target := review_actions.linked_change_target(entry.keeper, entry.item, change)) is not None))


def change_card_browser(root: Path) -> change_page.ReviewBrowser | None:
    try:
        return change_page.ReviewBrowser(*change_browser.browser_manifest(root / change_page.CONSOLE_FOLDER))
    except FileNotFoundError:
        return None


def linked_change_card(root: Path, address: str, key: str) -> str:
    members = staff.snapshot()
    zone = user_zone()
    change = review_page.read_linked_changes(root, {key}, members, zone=zone).get(key)
    browser = change_card_browser(root)
    if change is None or browser is None:
        raise review_items.ReviewRecordMissing('This change is unavailable.')
    target = review_actions.read_linked_change_target(address, change)
    assets: dict[str, str] = {}
    review_page.retain_asset(change, assets)
    return review_page.details(change, review_page.ReviewBodyInputs(
        browser, members, conf.read('review_links').whole('review_words_rows'), assets, zone,
        staff_names.StaffNames(members), linked_change=target))


def list_answer_ids(item: the_list.ListItem, change_keys: frozenset[str]) -> frozenset[the_list.UnreadAnswerId]:
    return frozenset(answer for answer in the_list.unread_answer_ids(item)
                     if not isinstance(answer, the_list.ReturnedAnswerId) or answer.source_key not in change_keys)


def log_toggle_html(log_id: str, count: int) -> str:
    """Item 1084: the log is folded under the buttons; one click opens it."""
    return (f'<button type="button" class="list-log-toggle" data-log-toggle aria-expanded="false" aria-controls="{log_id}-panel">'
            + f'<span class="list-chevron" aria-hidden="true">›</span>Log <b>{count}</b></button>')


def answer_state_text(item: the_list.ListItem, names: staff_names.StaffNames) -> str:
    """Item 1029: the status of a question item says the state of its answer, never the question again."""
    answered = [exchange for exchange in item.filed_exchanges if isinstance(exchange.answer, list_exchange.ExchangeAnswer)]
    if not answered:
        return ""
    actor = answered[-1].answerer
    who = actor.name if isinstance(actor, list_exchange.RecordedAnswerer) else owner_name(names.members, staff.StaffId(actor))
    return f"Answered by {who}."


def detail_panel(entry: ListRecord, sections: str, today: datetime, names: staff_names.StaffNames,
                 unread_answers: frozenset[the_list.UnreadAnswerId], progress: ListProgress, asks: str = "",
                 *, schedule: DisplayedSchedule = the_list.NoSchedule.UNSET, linked_items: str = "",
                 changes_html: str = '', change_keys: frozenset[str] = NO_CHANGE_KEYS, description: str = '',
                 links: ListLinks | None = None, signatures: ListSignatures | None = None) -> str:
    """Show one column: the newest status or question first, the fields, the buttons, then the folded log.

    Items 1029-1031, 1084 and 1087: the body shows no State and no ETA; the row shows them.
    """
    del schedule
    links = ListLinks.loaded(entry.keeper) if links is None else links
    item = entry.item
    question = the_list.question_item(item) is not the_list.NoQuestionItem.ORDINARY
    cards = filed_exchange_cards(item, today, names, unread_answers, change_keys=change_keys,
                                 answer_links=AnswerLinks(entry.keeper, links))
    shown_cards, logged_rows = shown_question_cards(cards)
    log = item_log(entry, today, names, unread_answers, extra_rows=logged_rows)
    log_id = html.escape('log-' + entry.key.replace('/', '-'), quote=True)
    asked = asked_words(item)
    latest_status = progress.latest_status
    status_time = progress.status_time if isinstance(progress.status_time, datetime) else None
    if question and (not latest_status.strip() or repeats_question(latest_status, asked)):
        latest_status = answer_state_text(item, names)
    delivered = the_list.delivered_status_lines(item)
    duplicate_status = bool(delivered) or (isinstance(item.report, the_list.ListReport)
                                           and latest_status.strip() == item.report.words.strip())
    newest_card = max((card.time for card in shown_cards if card.time is not None), default=None)
    # Item 1087: a question that is newer than the status takes the first place alone.
    question_is_newest = newest_card is not None and (status_time is None or newest_card > status_time)
    status = ''
    if latest_status and not duplicate_status and not (question_is_newest and not question):
        stamp = " · " + time_html(status_time, today) if status_time is not None else ""
        status = (f'<section class="list-field-latest_status list-lead"><h3>{FIELD_LABELS["latest_status"]}{stamp}</h3>'
                  + field_html("latest_status", latest_status, today, names) + '</section>')
    fields = ''.join(
        f'<section class="list-field-{field}"><h3>'
        + ('How to try' if field == "next_step" and awaits_check(item) else FIELD_LABELS[field]) + '</h3>'
        + (progress.next_step_html(link_urls=True) if field == "next_step" else field_html(field, value, today, names))
        + '</section>'
        for field, value in (("next_step", item.next_step), ("done_when", item.done_when))
        if (field != "next_step" or progress.show_next_step) and (not question or value))
    # Item 1029: the question card shows the question, so the description does not repeat it.
    if repeats_question(the_list.item_description(item), asked) and any(
            exchange.source is not list_exchange.Source.LIST and exchange.source_key not in change_keys
            for exchange in item.filed_exchanges):
        description = ''
    report = (review_page.list_report_details(
        item.report, words=the_list.item_description(item).strip() != item.report.words.strip())
        if isinstance(item.report, the_list.ListReport) else '')
    item_links = item_links_html(entry, log, progress.next_step)
    exchanges = ''.join(card.markup for card in shown_cards)
    lead = (exchanges + status) if question_is_newest or question else (status + exchanges)
    fingerprint = f' data-question-update="{the_list.question_update_fingerprint(item, change_keys)}"' if question else ''
    done = ('<section class="list-done" data-list-done><p class="list-done-mark"><span>✓ Done</span></p>'
            + ''.join(f'<p><span>{html.escape(label)}</span><span>{html.escape(text)}</span></p>'
                      for label, _, text in (line.partition(": ") for line in delivered))
            + '</section>') if delivered else ''
    count = log.markup.count(' data-log-index="')
    signature_template = (f'<template data-list-signatures="{html.escape(json.dumps(signatures), quote=True)}"></template>'
                          if signatures is not None else '')
    return ('<div class="list-panel list-panel-column"><div>' + needs_me_html(item) + done + report + asks
            + '<div class="list-lead-cards">' + lead + '</div>'
            + '<div class="list-item-fields">' + description + from_question_html(entry, links, today, names) + fields
            + '</div>' + changes_html + linked_items + item_links
            + f'<div data-list-item-content{fingerprint}>' + sections + '</div>'
            + log_toggle_html(log_id, count)
            + f'<div class="list-log-fold" id="{log_id}-panel" hidden>' + record_table.log_panel(log_id, log.markup) + '</div>'
            + '</div>' + signature_template + '</div>')


class LinkedReviewRead(StrEnum):
    FROM_DISK = "read from disk"
    AFTER_RENDER = "read after the first render"


type ReviewRecords = Mapping[str, review_items.ReviewItem]
type ImmediateReviewRecords = ReviewRecords | Literal[LinkedReviewRead.FROM_DISK]
type ReviewDisplay = ReviewRecords | Literal[LinkedReviewRead.AFTER_RENDER]


def _has_all_review_details(item: the_list.ListItem, reviews: ReviewRecords) -> bool:
    return all(key in reviews for key in review_detail_keys(item))


def read_linked_reviews(root: Path, *, members: staff.StaffSnapshot, sources: list[Path] | None = None,
                        history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL
                        ) -> list[review_items.ReviewItem]:
    """Read the Review records without assigning IDs to legacy questions."""
    return review_items.read(root, members=members, sources=sources, history_scope=history_scope)


def review_sources_current(stamps: Mapping[Path, record_store.FileStamp]) -> bool:
    """Check the files and directories read by the projection."""
    try:
        return all(record_store.file_stamp(path) == stamp for path, stamp in stamps.items())
    except OSError:
        return False


@dataclass(frozen=True)
class LinkedReviewProjection:
    root: Path
    members: staff.StaffSnapshot
    zone: ZoneInfo
    stamps: Mapping[Path, record_store.FileStamp]
    records: ReviewRecords


class LinkedReviewCache:
    """Reuse the disk projection and checked missing links while their sources match."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self.projection: LinkedReviewProjection | Literal[LinkedReviewRead.FROM_DISK] = LinkedReviewRead.FROM_DISK
        self._missing: tuple[set[str], Mapping[Path, record_store.FileStamp]] | None = None

    def read(self, root: Path, members: staff.StaffSnapshot, *, keys: Iterable[str] = (),
             sources: review_items.ReviewSourceStamps | None = None) -> ReviewRecords:
        """Read the linked reviews; sources gets the notice of each record a disk read could not load."""
        with self._lock:
            projection = self.projection
            zone = user_zone()
            if (isinstance(projection, LinkedReviewProjection) and projection.root == root
                    and projection.members == members and projection.zone == zone
                    and review_sources_current(projection.stamps)):
                reviews = projection.records
            else:
                self.projection = LinkedReviewRead.FROM_DISK
                self._missing = None
                reviews, stamps = self._read_disk(root, members, record_store.HistoryScope.CHECKOUT, sources)
                if stamps is not None:
                    self.projection = LinkedReviewProjection(root, members, zone, stamps, reviews)

            missing = {key for key in keys if key not in reviews and key.startswith(('question/', 'proposal/'))}
            if not missing:
                return reviews
            if self._missing is not None:
                known, stamps = self._missing
                if missing <= known and review_sources_current(stamps):
                    return reviews
            full, stamps = self._read_disk(root, members, record_store.HistoryScope.ALL, sources)
            absent = missing - full.keys()
            self._missing = (absent, stamps) if absent and stamps is not None else None
            return {**reviews, **{key: full[key] for key in missing & full.keys()}}

    @staticmethod
    def _read_disk(root: Path, members: staff.StaffSnapshot, history_scope: record_store.HistoryScope,
                   failures: review_items.ReviewSourceStamps | None
                   ) -> tuple[ReviewRecords, Mapping[Path, record_store.FileStamp] | None]:
        sources = review_items.LinkedReviewSourceStamps(failures.failure_filer if failures is not None else None)
        sources.extend((root, record_store.state_root(), conf.path('change_review'), conf.path('production')))
        try:
            items = read_linked_reviews(root, members=members, sources=sources, history_scope=history_scope)
        except change_review.ChangeReviewError:
            raise
        except (*console.ITEM_ERRORS, staff.StaffRefused, RegistrationFailure):
            pass
        else:
            if failures is not None:
                failures.notices.update(sources.notices)
            if not sources.retry_without_stamps:
                stamps = (sources.before_read
                          if not sources.notices and review_sources_current(sources.before_read) else None)
                return {item.key: item for item in items}, stamps
        items = read_linked_reviews(root, members=members, history_scope=history_scope)
        return {item.key: item for item in items}, None


def linked_reviews(root: Path, members: staff.StaffSnapshot, records: ImmediateReviewRecords,
                   items: Iterable[the_list.ListItem], *, defer_missing: bool = False,
                   disk_cache: LinkedReviewCache | None = None,
                   sources: review_items.ReviewSourceStamps | None = None) -> ReviewRecords:
    keys = {key for item in items for key in review_detail_keys(item)}
    if records is not LinkedReviewRead.FROM_DISK and (defer_missing or keys <= records.keys()):
        return records
    if disk_cache is None:
        return {review.key: review for review in read_linked_reviews(root, members=members, sources=sources)}
    return disk_cache.read(root, members, keys=keys, sources=sources)


def validation_result(report: the_list.ListReport, number: int, review: review_items.ReviewItem) -> str:
    if report.kind is the_list.ReportKind.VALIDATION and (
            problem := review_items.validation_problem(review, number, report.validation_log)):
        return review_page.section('Validation result', problem)
    return ''


def _report_review_details(item: the_list.ListItem, reviews: ReviewRecords, *,
                           change_keys: frozenset[str] = NO_CHANGE_KEYS) -> str:
    report = item.report
    if (not isinstance(report, the_list.ListReport) or report.evidence_key in change_keys
            or (review := reviews.get(report.evidence_key)) is None):
        return ''
    words = review_items.list_reply(review)
    if isinstance(source := review.source, review_items.InvestigationSource) and words == source.record.answer:
        # The report already shows the native investigation answer.
        words = ''
    details = review_page.answer_section(words) if words else ''
    return details + validation_result(report, item.number, review)


def linked_validation_result(item: the_list.ListItem, change: review_items.ReviewItem) -> str:
    """Show the result of the latest check for this change."""
    source = change.source
    assert isinstance(source, review_items.ChangeSource)
    log = review_events.decode(source.row.get('Review log', ''))
    for index in range(len(log) - 1, -1, -1):
        event = log[index]
        if event.who == 'nate' and event.words.partition(':')[0] == 'validate':
            problem = review_items.validation_problem(change, item.number, review_items.ValidationLogStart(index + 1))
            return review_page.section('Validation result', problem) if problem else ''
    if isinstance(item.report, the_list.ListReport) and item.report.evidence_key == change.key:
        return validation_result(item.report, item.number, change)
    return ''


def review_links(item: the_list.ListItem, reviews: ReviewDisplay, today: datetime, *,
                 change_keys: frozenset[str] = NO_CHANGE_KEYS) -> str:
    links = ''
    if reviews is not LinkedReviewRead.AFTER_RENDER:
        if keys := tuple(key for key in linked_review_keys(item) if key not in change_keys):
            cards = (review_card(identity, reviews) for identity in keys)
            links = ('<p>' + review_summary(item, reviews, today, change_keys=change_keys)
                     + '</p><p>' + ' · '.join(cards) + '</p>')
        links += _report_review_details(item, reviews, change_keys=change_keys)
    return '<div data-list-review-links>' + links + '</div>'


def render_review_updates(root: Path, members: staff.StaffSnapshot, review_records: ImmediateReviewRecords, *,
                          disk_cache: LinkedReviewCache | None = None) -> str:
    """Render Review links and report details for items on the List."""
    failures = record_store.RecordReadFailures()
    entries = [entry for entry in records(sources=failures) if review_detail_keys(entry.item)]
    notice = list_read_notice(f'List record {path.name}' for path in sorted(failures.unavailable))
    if not entries:
        return notice
    sources = review_items.ReviewSourceStamps(review_save_bug.file_source_failure)
    reviews = linked_reviews(root, members, review_records, (entry.item for entry in entries), disk_cache=disk_cache,
                             sources=sources)
    today = the_list.now()
    changes = review_page.read_linked_changes(root, {key for entry in entries for key in entry.item.reviews},
                                             members, zone=user_zone())
    updates: list[str] = []
    for entry in entries:
        incomplete = bool(sources.notices) and not _has_all_review_details(entry.item, reviews)
        if incomplete and not any(key in reviews for key in review_detail_keys(entry.item)):
            continue
        flag = ' data-list-review-read-incomplete' if incomplete else ''
        change_keys = item_changes(entry, changes).keys
        updates.append(f'<template data-list-review-key="{record_table.identity_attribute(entry.key)}"'
                       + f' data-list-review-version="{review_version(entry.item)}"{flag}>'
                       + '<span data-list-review-summary>'
                       + review_summary(entry.item, reviews, today, change_keys=change_keys) + '</span>'
                       + review_links(entry.item, reviews, today, change_keys=change_keys) + '</template>')
    if sources.notices:
        updates.append('<template data-list-review-read-error></template>')
    updates.append(notice)
    return ''.join(updates)


def review_version(item: the_list.ListItem) -> str:
    key = item.report.evidence_key if isinstance(item.report, the_list.ListReport) else ''
    return html.escape(json.dumps((str(item.updated), len(item.log), item.reviews, key)), quote=True)


def waiting_feedback_form(entry: ListRecord, secret: str, parking_label: str, members: staff.StaffSnapshot, *, unread: bool,
                          mark: TopPriorityMark, change_read: str = '', signatures: ListSignatures | None = None) -> str:
    top = top_button(mark)
    repair = repair_buttons(entry, members, repaired=False) if isinstance(entry.item.report, the_list.ListReport) else ''
    if not parking_label and not unread and not top and not repair:
        return ""
    parked = '' if parking_label else ' hidden'
    unpark = parked if entry.item.state != the_list.ItemState.CLOSED else ' hidden'
    key = html.escape(entry.key.replace('/', '-'), quote=True)
    note = 'Parked until ' + parking_label if parking_label else ''
    read = mark_read_button(suggested_action(entry.item.state, works_shown=False, unread=unread)) if unread else ''
    closed = ' data-closed-actions' if entry.item.state is the_list.ItemState.CLOSED else ''
    return (FEEDBACK_FORM + f' data-waiting-actions{closed}>'
            + signed_form_fields(entry, secret, change_read=change_read, signatures=signatures)
            + '<input type="hidden" name="words"><input type="hidden" name="until">'
            + f'<p data-parked-detail{parked}>{note}</p>'
            + '<div class="list-actions">' + read + top
            + '<div class="list-parking-actions">'
            + f'<button name="action" value="unpark" id="unpark-{key}"{unpark}>Unpark</button></div></div>'
            + repair + '<span role="status" data-send-status hidden></span></form>')


TagChipAction = Literal["all", "filter", "row", "remove", "choice", "create"]


class NoTagCount(Enum):
    HIDDEN = "hide the count"


class TagCountSlot(Enum):
    TEMPLATE = "fill the count in the browser"


def tag_chip(text: str, action: TagChipAction, count: int | NoTagCount | TagCountSlot = NoTagCount.HIDDEN,
             *, pressed: bool = False) -> str:
    value = html.escape(text, quote=True)
    attrs = f'data-tag-{action} data-list-tag="{value}"'
    if action in ("all", "filter", "row"):
        attrs += f' aria-pressed="{str(pressed).lower()}"'
    elif action == "remove":
        attrs += f' aria-label="Remove tag {value}"'
    if action == "filter" and count == 0:
        attrs += ' data-tag-empty'
    label = f'<span data-tag-label>{value}</span>'
    if action == "remove":
        label += '<span aria-hidden="true">×</span>'
    if isinstance(count, int):
        label += f'<b>{count}</b>'
    elif count is TagCountSlot.TEMPLATE:
        label += '<b></b>'
    return f'<button type="button" class="list-tag-chip" {attrs}>{label}</button>'


def tag_templates() -> str:
    chips = (tag_chip("", "filter", TagCountSlot.TEMPLATE) + tag_chip("", "row") + tag_chip("", "remove")
             + tag_chip("", "choice", TagCountSlot.TEMPLATE) + tag_chip("", "create"))
    return ('<template id="list-tag-chips">' + chips + '</template>'
            + '<template id="list-row-tag">' + row_tag_html("", pressed=False) + '</template>')


def row_tag_html(tag: str, *, pressed: bool) -> str:
    """List 1088: a row tag filters the List; its x removes the tag from the item."""
    value = html.escape(tag, quote=True)
    return (f'<span class="list-row-tag" data-row-tag="{value}">' + tag_chip(tag, "row", pressed=pressed)
            + f'<button type="button" class="list-row-tag-remove" data-tag-remove data-list-tag="{value}"'
            + f' aria-label="Remove tag {value}" title="Remove tag {value}">×</button></span>')


def tag_cell(item: the_list.ListItem, selected_tags: frozenset[str]) -> str:
    """List 1088: the Tags column holds the tags of the item and the field that adds one."""
    chips = ''.join(row_tag_html(tag.text, pressed=tag.text in selected_tags) for tag in item.tags)
    group = f'<div class="list-row-tags" data-row-tags>{chips}</div>' if chips else ''
    return ('<div class="list-tag-cell" data-tag-editor>' + group
            + tag_field("Add tag") + '<p data-tag-pending role="status" hidden></p>'
            + '<p data-tag-error role="status" hidden></p></div>')


def tag_field(label: str) -> str:
    return ('<div class="list-tag-field"><input type="text" data-tag-input'
            + f' aria-label="{label}" autocomplete="off" placeholder="+ tag">'
            + '<div data-tag-choices role="group" aria-label="Tag suggestions" hidden></div></div>')


def tag_filter(counts: Counter[str], all_count: int, selected: frozenset[str]) -> str:
    """Render the tag choices of the Tag pop-up, the most used tag first."""
    chips = tag_chip("All", "all", all_count, pressed=not selected) + ''.join(
        tag_chip(tag, "filter", counts[tag], pressed=tag in selected)
        for tag in sorted(counts.keys() | selected, key=lambda tag: (-counts[tag], tag.encode("utf-16-be"))))
    return record_table.labelled_chip_row(
        "Tag", '<div data-tag-filter-chips>' + chips + '</div>'
        + '<button type="button" data-tag-chip hidden></button>',
        chip_classes="list-tag-filter", chip_id="list-tag")


def filter_picker(key: str, name: str, value: str, count: int, *, selected: bool, typing: str,
                  input_id: str, choices: str) -> str:
    """Render one Filter line pill with its pop-up to select or type a value."""
    pop = f'list-{key}-picker'
    state = ' data-picker-selected' if selected else ''
    return (f'<div class="list-picker" data-picker="{key}"{state}><span class="list-picker-pill">'
            + f'<button type="button" data-picker-open aria-expanded="false" aria-controls="{pop}">'
            + f'<span class="list-picker-name">{name}</span><span data-picker-value>{html.escape(value)}</span>'
            + f'<b data-picker-count>{count}</b><span class="list-picker-caret" aria-hidden="true">▼</span></button>'
            + f'<button type="button" data-picker-clear aria-label="Clear the {name} filter"'
            + f'{"" if selected else " hidden"}>✕</button></span>'
            + f'<div class="list-picker-pop" id="{pop}" data-picker-pop hidden>'
            + f'<input type="text" id="{input_id}" data-picker-input aria-label="{typing}" placeholder="{typing}"'
            + ' autocomplete="off">' + choices + '</div></div>')


def filter_line(owners: list[record_table.Chip], owner_selected: str, tag_counts: Counter[str],
                tag_all_count: int, tags: frozenset[str], tag_selected_count: int) -> str:
    """Render the one Filter line with the Owner pill and the Tag pill."""
    owner = next((chip for chip in owners if chip.value == owner_selected), owners[0])
    owner_name = html.unescape(re.sub(r'<[^>]*>', '', owner.label_html))
    owner_picker = filter_picker(
        "owner", "Owner", owner_name, owner.count or 0, selected=owner.value != "all", typing="Type an owner",
        input_id="list-owner-type",
        choices=record_table.chip_row('Owner', owners, owner_selected, encode_values=True))
    tag_order = sorted(tags, key=lambda tag: tag.encode("utf-16-be"))
    tag_picker = filter_picker(
        "tag", "Tag", ', '.join(tag_order) or "All", tag_selected_count if tags else tag_all_count,
        selected=bool(tags), typing="Type a tag", input_id="list-tag-search",
        choices=tag_filter(tag_counts, tag_all_count, tags))
    return ('<div class="record-filter-row list-filter-line"><span aria-hidden="true">Filter</span>'
            + '<div role="group" aria-label="Filter">' + owner_picker + tag_picker + '</div></div>')


def details(entry: ListRecord, today: datetime, secret: str, reviews: ReviewDisplay,
            names: staff_names.StaffNames, visibility: the_list.WaitingForAnswer | the_list.QuestionAttention,
            unread_answers: frozenset[the_list.UnreadAnswerId], *, parking_label: str,
            schedule: DisplayedSchedule, mark: TopPriorityMark, progress: ListProgress,
            routing: the_list.ListQuestionRouting, linked_items: str = "", changes_html: str = '',
            change_keys: frozenset[str] = NO_CHANGE_KEYS, change_read: str = '', links: ListLinks | None = None) -> str:
    item = entry.item
    links = ListLinks.loaded(entry.keeper) if links is None else links
    if item.state is the_list.ItemState.CLOSED:
        return closed_detail(entry, today, secret, names, unread_answers, progress, linked_items=linked_items,
                             reviews={} if reviews is LinkedReviewRead.AFTER_RENDER else reviews, links=links)
    waiting = isinstance(visibility, the_list.WaitingForAnswer) and not awaits_check(item)
    sections = review_links(item, reviews, today, change_keys=change_keys) + waiting_note(entry, names, hidden=not waiting)
    failed = visibility.failed if isinstance(visibility, the_list.QuestionAttention) else NO_FAILED_QUESTIONS
    questions = (panel_questions(item, today, unread_answers, failed, answer_links=AnswerLinks(entry.keeper, links))
                 if isinstance(schedule, the_list.NoSchedule) else '')
    if waiting:
        questions = '<div data-waiting-questions>' + questions + '</div>'
    waits_for_answer = (the_list.question_item(item) is the_list.QuestionItemKind.TO_NATE
                        and the_list.ItemMark.NEEDS_ME in item.marks)
    signatures = item_signatures(entry, secret)
    if waits_for_answer:
        can_read = the_list.question_can_mark_read(item, unread_answers, shown_linked_answer=bool(change_read))
        form = waiting_feedback_form(entry, secret, "", names.members, unread=can_read,
                                     mark=TopPriorityMark.HIDDEN, change_read=change_read, signatures=signatures)
    else:
        form = feedback_form(entry, secret, members=names.members, parking_label=parking_label, schedule=schedule,
                             today=today, mark=mark, routing=routing, unread_answers=unread_answers,
                             change_read=change_read, signatures=signatures)
    return detail_panel(
        entry, sections + questions + form + saved_words_retry_source(entry), today, names, unread_answers, progress,
        ask_boxes(entry, secret, names, signatures),
        schedule=schedule, linked_items=linked_items, changes_html=changes_html, change_keys=change_keys,
        description=description_section(entry, secret), links=links, signatures=signatures)


def closed_detail(entry: ListRecord, today: datetime, secret: str, names: staff_names.StaffNames,
                  unread_answers: frozenset[the_list.UnreadAnswerId], progress: ListProgress,
                  *, reviews: ReviewRecords, linked_items: str = "", links: ListLinks | None = None) -> str:
    item = entry.item
    links = ListLinks.loaded(entry.keeper) if links is None else links
    can_read = the_list.question_can_mark_read(item, unread_answers)
    signatures = item_signatures(entry, secret)
    if linked_numbers(item):
        request, token = signed_item_request(entry, secret)
        signatures["link"] = {"request": request, "token": token}
    sections = _report_review_details(item, reviews) + closed_note(item, names, today.tzinfo)
    if can_read:
        sections += panel_questions(item, today, unread_answers, answer_links=AnswerLinks(entry.keeper, links)) + waiting_feedback_form(
            entry, secret, "", names.members, unread=True, mark=TopPriorityMark.HIDDEN, signatures=signatures)
    return detail_panel(entry, sections, today, names, unread_answers if can_read else frozenset(), progress,
                        linked_items=linked_items, description=description_section(entry, secret), links=links,
                        signatures=signatures)


def render_item_detail(root: Path, entry: ListRecord, *, status: change_page.DeliveryStatus,
                       review_records: ImmediateReviewRecords) -> bytes:
    """Render the detail for a single List record."""
    item = entry.item
    today = the_list.now().astimezone(user_zone())
    names = staff_names.StaffNames(staff.snapshot())
    changes = item_changes(entry, review_page.read_linked_changes(root, set(item.reviews), names.members, zone=user_zone()))
    change_answers = changes.unread_answers()
    if isinstance(review_records, review_page.ReviewCardRecords) and item.state is not the_list.ItemState.CLOSED:
        review_records = review_records.for_list_detail(review_detail_keys(item))
    reviews: ReviewRecords = (linked_reviews(root, names.members, review_records, (item,))
                              if review_detail_keys(item, change_keys=changes.keys) else {})
    visibility = (the_list.question_visibility(entry.keeper, item, status)
                  if item.state is not the_list.ItemState.CLOSED and the_list.has_open_question(item)
                  else the_list.QuestionAttention())
    schedule = schedule_display(item)
    parked = the_list.parking_active(item.parked_until, today)
    routing = list_routing(names.members, conf.read("review_links"))
    secret = form_secret(root)
    links = ListLinks.loaded(entry.keeper)
    body = details(entry, today, secret, reviews, names, visibility, list_answer_ids(item, changes.keys),
                   parking_label=field_html("parked_until", item.parked_until, today, names) if parked else "",
                   schedule=schedule, mark=top_priority_mark(TopPriority.SHOWN, names.members, item),
                   progress=item_progress(item, names, schedule), routing=routing,
                   linked_items=single_linked_items_html(entry, links), links=links,
                   changes_html=render_item_changes(item, changes, change_card_browser(root) if changes.items else None,
                                                    change_answers, names.members),
                   change_keys=changes.keys, change_read=change_read_data(change_answers))
    revision = detail_revision(entry, body, secret)
    return f'<div data-list-card-detail data-detail-revision="{revision}">{body}</div>'.encode()


# A pasted file path: in quotes, bare with plain spaces up to a file name, or bare with backslash spaces.
# A bare path has two or more parts, so a command such as /new_item stays searchable.
# A cut title can end inside an open quote.
_PASTED_PATH = re.compile("|".join((r"""(["'`])(?:file://)?(?:~/|/[^/\s"'`]+/)[^\n]*?(?:\1|$)""",
                                     r"(?<!\S)(?:file://)?(?:~/|/[^/\s]+/)[^\n]*?"
                                     + r"\.(?i:png|jpe?g|gif|webp|heic|pdf|mov|mp4|txt|log|md|json)(?![\w.])",
                                     r"(?<!\S)(?:file://)?(?:~/|/[^/\s]+/)(?:\\ |\S)*")))


def request_search_words(item: the_list.ListItem) -> str:
    """Read the request words that the text search matches, without pasted file paths."""
    return _PASTED_PATH.sub(" ", the_list.added_words(item))


# Lucide pencil, from github.com/lucide-icons/lucide/blob/main/icons/pencil.svg.
TITLE_PENCIL = (
    '<svg class="lucide lucide-pencil" width="15" height="15" viewBox="0 0 24 24"'
    ' fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
    ' aria-hidden="true" focusable="false">'
    '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352'
    'a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/></svg>'
)


def description_body_html(item: the_list.ListItem) -> str:
    text = the_list.item_description(item)
    return item_text_html(text, paragraphs=True) if text else '<span class="description-empty">No description yet.</span>'


def description_section(entry: ListRecord, secret: str) -> str:
    """Show the description and its editor for an open item."""
    item = entry.item
    before = html.escape(the_list.item_description(item), quote=True)
    editor = button = ''
    if secret and item.state is not the_list.ItemState.CLOSED:
        button = ('<button type="button" data-edit-description aria-label="Edit description"'
                  f' title="Edit description">{TITLE_PENCIL}</button>')
        editor = ('<form data-description-editor novalidate hidden>'
                  '<textarea name="description" rows="6" aria-label="Item description" required>'
                  '</textarea><div><button type="submit">Save</button>'
                  '<button type="button" data-cancel-description>Cancel</button></div></form>'
                  '<p data-description-error role="status" hidden></p>')
    return (f'<section class="list-field-description" data-description="{before}"><h3>Description{button}</h3>'
            f'<div class="description-box" data-description-text>{description_body_html(item)}</div>{editor}</section>')


TITLE_EDITOR_TEMPLATE = (
    '<template data-list-title-template><div data-title-controls>'
    '<span data-title-line><button type="button" data-edit-title'
    f' aria-label="Edit title" title="Edit title">{TITLE_PENCIL}</button></span>'
    '<form data-title-editor novalidate hidden><input type="text" name="title" aria-label="Item title" required>'
    '<button type="submit">Save</button><button type="button" data-cancel-title>Cancel</button></form>'
    '<p data-title-error role="status" hidden></p></div></template>'
)

VALUE_PICKER_TEMPLATE = (
    '<template id="list-value-picker"><div class="list-value-picker">'
    '<span data-value-pills></span>'
    '<input type="text" role="combobox" aria-autocomplete="list" aria-expanded="false" autocomplete="off">'
    '<div data-value-choices role="listbox" popover="manual"></div></div>'
    '<span data-value-pill><span></span><button type="button">×</button></span></template>'
)

OPEN_TAG_EDITOR_TEMPLATE = (
    '<template id="list-open-tag-editor"><div data-open-tag-editor>'
    '<p data-tag-pending role="status" hidden></p><p data-tag-error role="status" hidden></p></div></template>'
)

def item_rows(entry: ListRecord, names: staff_names.StaffNames, today: datetime, index: int, secret: str,
              reviews: ReviewDisplay, *, owner_cell: str, owner_sort: str, search_text: SearchText, parked: bool,
              open_question: bool, asked_after_park: bool = False, open_ask: bool, visibility: the_list.WaitingForAnswer | the_list.QuestionAttention,
              unread_answers: frozenset[the_list.UnreadAnswerId],
              schedule: DisplayedSchedule, mark: TopPriorityMark, selected_tags: frozenset[str],
              hidden: bool = False, linked_records: Mapping[tuple[Path, int], ListRecord], links: ListLinks,
              change_keys: frozenset[str] = NO_CHANGE_KEYS, change_unread: datetime | None = None,
              change_read: str = '',
              change_versions: tuple[tuple[review_items.ReviewItem, change_page.LinkedChange], ...] = (),
              chip: ListChip) -> str:
    item = entry.item
    producer = owner_name(names.members, item.producer)
    unread_at = item.unread_at
    unread = isinstance(unread_at, datetime)
    waiting = isinstance(visibility, the_list.WaitingForAnswer)
    progress = item_progress(item, names, schedule)
    scheduled = not isinstance(schedule, the_list.NoSchedule)
    eta, _ = displayed_work(item, schedule)
    due = the_list.eta_due(eta)
    timed = shows_eta(item, eta, scheduled=scheduled)
    eta_sort = eta_sort_value(eta, today, timed=timed)
    shown_state = primary_mark(item.state, item.marks) or item.state
    values = (item.number, owner_sort, producer.casefold(), item.title.casefold(), shown_state.value.casefold(),
              progress.next_step.casefold(), eta_sort,
              max(unread_at.timestamp() if unread else 0, change_unread.timestamp() if change_unread else 0))
    parking = (the_list.ParkUntilDelivered.DELIVERED.value
               if item.parked_until is the_list.ParkUntilDelivered.DELIVERED else str(parked).lower())
    key = entry.key
    open_followup = the_list.has_open_followup(item)
    attributes = {
        "key": key, "item-id": entry.browser_id, "number": str(item.number), "owner": str(item.owner),
        "producer": item.producer,
        "item-type": type_value(the_list.item_type(item)),
        "state": item.state.value, "marks": json.dumps(the_list.ordered_marks(item.marks)),
        "unread": str(unread).lower(), "parked": parking, "waiting-for-answer": str(waiting).lower(),
        "open-question": str(open_question).lower(),
        "unread-delivery": str(the_list.unread_delivery(item)).lower(),
        "unread-answer": str(bool(unread_answers)).lower(),
        "title": search_text.title, "owner-name": search_text.owner,
        "order": str(index), "sort-values": json.dumps(values, ensure_ascii=False),
    }
    for name, active in (
        ("keeper-produces", item.producer == entry.keeper), ("open-followup", open_followup),
        ("asked-after-park", asked_after_park), ("open-ask", open_ask),
    ):
        if active:
            attributes[name] = "true"
    if search_text.request:
        attributes["request-words"] = search_text.request
    if change_unread is not None:
        attributes["unread-change"] = "true"
        attributes["change-answer-time"] = str(change_unread.timestamp())
    if isinstance(item.report, the_list.ListReport):
        attributes["report"] = item.report.kind.value
    if isinstance(question_kind := the_list.question_item(item), the_list.QuestionItemKind):
        attributes["question-item"] = question_kind.value
        attributes["question-update"] = the_list.question_update_fingerprint(item, change_keys)
    keys = linked_review_keys(item)
    if keys:
        attributes["list-review-keys"] = json.dumps(keys, ensure_ascii=False)
    attrs = ''
    for name, value in attributes.items():
        escaped = (record_table.identity_attribute(value) if name in ("key", "owner", "producer")
                   else html.escape(value, quote=True))
        attrs += f' data-{name}="{escaped}"'
    row_id = key.replace("/", "-")
    panel = f"list-detail-{row_id}"
    number = page_frame.list_row_toggle(str(item.number), f"Show item {item.number}",
                                        aria_controls=panel, id=f"list-toggle-{row_id}")
    row_id, panel = html.escape(row_id), html.escape(panel)
    title = type_icon(the_list.item_type(item)) + '<strong>' + html.escape(item.title) + '</strong>'
    if mark is TopPriorityMark.TOP_ITEM:
        title = TOP_ITEM_MARK + title
    if item.unit:
        title += '<small>' + field_html("unit", item.unit, today, names) + '</small>'
    if item.tags:
        tags = html.escape(json.dumps([tag.text for tag in item.tags], ensure_ascii=False), quote=True)
        attrs += f' data-tags="{tags}"'
    state = item_state_badges(item, chip) + waits_html(item, links)
    if (unread_answers or change_unread is not None) and the_list.ItemMark.NEW_ANSWER not in item.marks:
        state += question_path.NEW_ANSWER_HTML
    state += state_note_html(item)
    if stamp := report_state_time(item, today):
        state += '<small data-list-state-time>' + stamp + '</small>'
    if open_question:
        state += producer_answering_note(names)
    state += check_row_html(item, today, parked=parked or scheduled)
    if scheduled:
        state += '<small data-scheduled-note>' + html.escape(schedule_label(schedule, today)) + '</small>'
        state += delay_note_html(item)
    parking_label = field_html("parked_until", item.parked_until, today, names) if parked else ""
    if parking_label:
        state += '<small data-parked-note>Parked until ' + parking_label + '</small>'
    if reviews is LinkedReviewRead.AFTER_RENDER and review_detail_keys(item, change_keys=change_keys):
        attrs += f' data-list-review-version="{review_version(item)}"'
    if any(identity not in change_keys for identity in keys):
        if reviews is LinkedReviewRead.AFTER_RENDER:
            state += f'<small data-list-review-summary="{REVIEW_UNAVAILABLE}">Checking linked reviews…</small>'
        else:
            state += ('<small data-list-review-summary>'
                      + review_summary(item, reviews, today, change_keys=change_keys) + '</small>')
    sent = the_list.feedback_notice_time(item)
    if isinstance(sent, datetime):
        feedback = tuple(notice for notice in the_list.feedback_requests(item).values() if notice.can_deliver())[-1]
        if feedback.state == "alerted" and not feedback.studio_save_notice:
            recipient_id = feedback.recipient_id(entry.keeper)
            recipient = names.html(recipient_id, owner_name(names.members, recipient_id))
            alert = names.html(feedback.alerted_to) + " told" if feedback.alerted_to else "no showrunner for alert"
            notice = f"not sent to {recipient}; {alert}"
            state += '<small data-feedback-notice>' + notice + ", " + html.escape(list_time(sent, today)) + '</small>'
    overdue = timed and not scheduled and due is not None and due < today
    eta_class = "list-eta warning" if overdue else "list-eta"
    full_eta = html.escape(eta_text(eta, today)) if timed else "—"
    short_eta = eta_cell_text(eta, today) if timed else "—"
    eta_cell = (f'<span class="{eta_class}" id="list-eta-{row_id}" tabindex="0" title="{full_eta}">'
                + f'<span class="list-eta-text">{eta_lines_html(short_eta)}</span>'
                + f'<span class="list-eta-full" aria-hidden="true">{full_eta}</span></span>')
    cells = (number, owner_cell, field_html("producer", item.producer, today, names),
             title, state, "—" if item.state == the_list.ItemState.CLOSED else progress.next_step_html(), eta_cell,
             tag_cell(item, selected_tags))
    row = ''.join(f'<td' + (' class="record-id"' if label == '#' else '')
                  + f' data-label="{label}">{cell}</td>' for label, cell in zip(HEADERS, cells))
    hidden_attr = ' hidden' if hidden else ''
    linked_review_versions = (() if reviews is LinkedReviewRead.AFTER_RENDER
                              else tuple(reviews[key] for key in keys if key in reviews))
    sequence = ItemSequence.of(item, links)
    version_data = (entry.keeper, item, mark, visibility, parked,
                    related_card_version(entry, linked_records, links, sequence),
                    linked_review_versions, change_read, change_versions)
    # A keeper change or a signing key change requires new forms.
    card_version = hmac.new(secret.encode(), repr(version_data).encode(), hashlib.sha256).hexdigest()[:24]
    return (f'<tbody data-list-item{attrs} data-list-card-version="{card_version}" data-detail-revision="{card_version}"'
            + f'{hidden_attr}><tr class="list-row">' + row
            + f'</tr><tr data-detail id="{panel}" hidden><td colspan="{len(HEADERS)}"></td></tr></tbody>')


def detail_revision(entry: ListRecord, body: str, secret: str) -> str:
    version = re.sub(r'<div data-list-review-links>.*?</div>', '', body, count=1, flags=re.DOTALL)
    version = re.sub(r'<template data-list-signatures="[^"]*"></template>', '', version, count=1)
    # Keep the feedback fingerprints in the detail revision.
    version = re.sub(r'(name="request" value=")[a-f0-9]{32}', r'\1', version)
    version = re.sub(r'(name="token" value=")[a-f0-9]{64}', r'\1', version)
    return hmac.new(secret.encode(), f'list-detail:{entry.key}\0{entry.item.updated}\0{entry.item.title}\0{version}'.encode(),
                    hashlib.sha256).hexdigest()

@dataclass(frozen=True)
class ListQuestionDelivery:
    delivery: change_page.MessageDelivery
    status: change_page.DeliveryStatus


class UnparkOutcome(Enum):
    """The Unpark result to report on the List page."""

    CLEARED = "cleared"
    CLEARED_NEWER_PARKING_ACTIVE = "cleared_newer_parking_active"
    EXPIRED = the_list.UnparkNoChangeReason.EXPIRED.value
    NO_ACTIVE_PARKING = the_list.UnparkNoChangeReason.NO_ACTIVE_PARKING.value


@dataclass(frozen=True)
class ListUnparkSubmission:
    outcome: UnparkOutcome
    delivery: ListFeedbackDelivery | change_page.NoMessageDelivery

    def response_outcome(self, current: SavedActionState) -> UnparkOutcome:
        if self.outcome is UnparkOutcome.CLEARED and current["parked"] == "true":
            return UnparkOutcome.CLEARED_NEWER_PARKING_ACTIVE
        return self.outcome


ListActionNotice = ListFeedbackDelivery | ListQuestionDelivery | ListUnparkSubmission | change_page.NoMessageDelivery


@dataclass(frozen=True)
class ListActionWithWords:
    action: ListActionNotice
    words: ListFeedbackDelivery


@dataclass(frozen=True)
class PriorityWordsDelivery:
    words: ListFeedbackDelivery
    send_pending: bool
    outcome: Literal["saved", "unknown"]


class RefusedPriorityWords(Enum):
    NOT_SAVED = "not_saved"


ListActionSubmission = ListActionNotice | ListActionWithWords | PriorityWordsDelivery | RefusedPriorityWords


class NotFixedReceiptState(StrEnum):
    ABSENT = "absent"
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    REFUSED = "refused"


class NotFixedReceipt(TypedDict):
    request: str
    state: NotFixedReceiptState


class ListTagAction(StrEnum):
    ADD = "add-tag"
    REMOVE = "remove-tag"


@dataclass(frozen=True)
class TagRemoval:
    request: str
    tag: the_list.Tag

    def source_prefix(self, source: str = the_list.PAGE_SOURCE) -> str:
        fingerprint = hashlib.sha256(json.dumps((self.request, self.tag.text)).encode()).hexdigest()
        return f"{source} tag removal {fingerprint}."

    def recover_removed_tags(self, item: the_list.ListItem) -> list[str]:
        if self.tag in item.tags:
            return []
        prefixes = tuple(self.source_prefix(source) for source in the_list.PAGE_SOURCES)
        for entry in reversed(item.log):
            if isinstance(entry.what, the_list.TagsChanged):
                if self.tag in entry.what.tags:
                    break
                if entry.source.startswith(prefixes):
                    return [self.tag.text]
        return []


class NoTagRemoval(Enum):
    CHECK_CURRENT_TAGS = "read current tags without checking a removal"



class SavedActionState(TypedDict):
    unread: str
    unread_sort: float
    item_state: str
    item_marks: NotRequired[str]
    parked: str
    parked_until: str
    check_html: str
    waiting_for_answer: str
    open_question: str
    open_followup: NotRequired[str]
    asked_after_park: NotRequired[str]
    open_ask: str
    unread_delivery: NotRequired[str]
    unread_answer: NotRequired[str]
    waiting_details_html: NotRequired[str]
    review_summary_html: NotRequired[str]
    park_request_saved: NotRequired[bool]
    not_fixed_receipt: NotRequired[NotFixedReceipt]
    change_answer_time: NotRequired[float]
    detail_html: NotRequired[str]
    detail_revision: NotRequired[str]
    detail_closed: NotRequired[bool]
    state_time_html: NotRequired[str]
    remove_request_saved: NotRequired[bool]
    scheduled_note: NotRequired[str]
    next_step_html: NotRequired[str]
    next_step_sort: NotRequired[str]
    eta_short: NotRequired[str]
    eta_full: NotRequired[str]
    eta_sort: NotRequired[tuple[int, float | str]]
    top_band_html: NotRequired[str]
    tags: NotRequired[list[str]]
    removed_tags: NotRequired[list[str]]
    linked_items_html: NotRequired[str]
    title: NotRequired[str]
    title_sort: NotRequired[str]
    description: NotRequired[str]
    description_html: NotRequired[str]


def saved_action_state(keeper: str, identity: str, *, status: change_page.DeliveryStatus | None = None,
                       park_request: str = "",
                       not_fixed_request: str = "",
                       review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                       include_detail: bool = False, top_priority: TopPriority = TopPriority.HIDDEN,
                       tag_removal: TagRemoval | NoTagRemoval = NoTagRemoval.CHECK_CURRENT_TAGS) -> SavedActionState:
    owner = staff.StaffId(keeper)
    item = the_list.load(owner, identity)
    saved = action_state(owner, item, status=status, park_request=park_request,
                         not_fixed_request=not_fixed_request, review_records=review_records, include_detail=include_detail, top_priority=top_priority,
                         read_closed_detail=not (park_request or not_fixed_request))
    if include_detail:
        saved.update(title=item.title, title_sort=item.title.casefold())
    saved["tags"] = [tag.text for tag in item.tags]
    if isinstance(tag_removal, TagRemoval):
        saved["removed_tags"] = tag_removal.recover_removed_tags(item)
    return saved


def action_state(owner: staff.StaffId, item: the_list.ListItem, *,
                 status: change_page.DeliveryStatus | None = None, park_request: str = "",
                 not_fixed_request: str = "",
                 review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                 include_detail: bool = False, top_priority: TopPriority = TopPriority.HIDDEN,
                 include_top_band: bool = False,
                 read_closed_detail: bool = False) -> SavedActionState:
    zone = user_zone()
    today = the_list.now()
    local_today = today.astimezone(zone)
    parking = item.parked_until
    parked_until = (parked_label(parking, zone)
                    if parking is not the_list.NoTimestamp.UNSET and the_list.parking_active(parking, today) else "")
    parked = bool(parked_until)
    schedule = schedule_display(item)
    scheduled = not isinstance(schedule, the_list.NoSchedule)
    unread = item.unread_at
    unread_answers = the_list.unread_answer_ids(item)
    reading = status if status is not None else change_page.DeliveryStatus(review_link.review_root())
    open_question = item.state != the_list.ItemState.CLOSED and the_list.has_open_question(item)
    visibility = (the_list.question_visibility(owner, item, reading) if open_question
                  else the_list.QuestionAttention())
    waiting = isinstance(visibility, the_list.WaitingForAnswer)
    members = staff.snapshot()
    open_ask = bool(the_list.answerable_asks(item, members))
    saved: SavedActionState = {"unread": str(isinstance(unread, datetime)).lower(),
                               "unread_sort": unread.timestamp() if isinstance(unread, datetime) else 0,
                               "item_state": item.state.value,
                               "item_marks": json.dumps(the_list.ordered_marks(item.marks)),
                               "parked": str(parked).lower(), "parked_until": parked_until,
                               "check_html": check_row_html(item, local_today, parked=parked or scheduled),
                               "waiting_for_answer": str(waiting).lower(),
                               "open_question": str(open_question).lower(),
                               "open_followup": str(the_list.has_open_followup(item)).lower(),
                               "asked_after_park": str(parked and the_list.asked_after_park(item)).lower(),
                               "open_ask": str(open_ask).lower(),
                               "unread_delivery": str(the_list.unread_delivery(item)).lower(),
                               "unread_answer": str(bool(unread_answers)).lower()}
    if include_top_band:
        saved["top_band_html"] = (
            top_item_band(ListRecord(owner, item), local_today, staff_names.StaffNames(members))
            if top_priority_mark(top_priority, members, item) is TopPriorityMark.TOP_ITEM else "")
    if scheduled:
        saved["scheduled_note"] = schedule_label(schedule, local_today)
    if include_detail:
        eta, _ = displayed_work(item, schedule)
        timed = shows_eta(item, eta, scheduled=scheduled)
        saved.update(eta_short=eta_cell_text(eta, local_today) if timed else "—",
                     eta_full=eta_text(eta, local_today) if timed else "—",
                     eta_sort=eta_sort_value(eta, local_today, timed=timed))
    if park_request:
        try:
            park_prefix, retry = ListFormRequestPrefix.parse(park_request)
        except question_record.AnswerRefused:
            # Older receipts can have opaque request IDs.
            pass
        else:
            park_request = park_prefix.format() + retry
        saved["park_request_saved"] = the_list.has_park_receipt(item, park_request)
        saved["remove_request_saved"] = (
            the_list.remove_receipt(item, park_request) is not the_list.NoPageRequest.ABSENT)
    if not_fixed_request:
        prefix, retry = ListFormRequestPrefix.parse(not_fixed_request)
        request = prefix.format() + retry
        feedback = the_list.feedback_requests(item).get(request)
        state = NotFixedReceiptState.ABSENT
        if feedback is not None and feedback.action is the_list.ReportVerdict.NOT_FIXED:
            state = (NotFixedReceiptState.DELIVERED if feedback.state == "sent" else NotFixedReceiptState.ACCEPTED)
        saved["not_fixed_receipt"] = NotFixedReceipt(request=request, state=state)
    has_detail = waiting or include_detail and item.state != the_list.ItemState.CLOSED
    report = isinstance(item.report, the_list.ListReport)
    if include_detail and item.state == the_list.ItemState.CLOSED:
        saved["detail_closed"] = True
    if not (report or has_detail or include_detail):
        return saved
    names = staff_names.StaffNames(members)
    progress = item_progress(item, names, schedule)
    if report:
        saved["state_time_html"] = report_state_time(item, local_today)
    if report or include_detail:
        saved["next_step_html"] = progress.next_step_html()
        saved["next_step_sort"] = progress.next_step.casefold()
    read_closed = read_closed_detail and saved.get("detail_closed", False)
    reviews: ReviewRecords = {}
    if (has_detail and review_detail_keys(item)) or (read_closed and report):
        try:
            reviews = linked_reviews(reading.root, members, review_records, (item,))
        except (OSError, ValueError, change_review.ChangeReviewError) as error:
            print(f"review-links List links: {error}", file=sys.stderr)
            if review_records is not LinkedReviewRead.FROM_DISK:
                reviews = review_records
    if read_closed:
        saved["detail_html"] = closed_detail(ListRecord(owner, item), local_today, form_secret(reading.root),
                                             names, unread_answers, progress, reviews=reviews)
    if has_detail:
        secret = form_secret(reading.root)
        entry = ListRecord(owner, item)
        changes = item_changes(entry, review_page.read_linked_changes(reading.root, set(item.reviews), members, zone=zone))
        if linked_review_keys(item):
            saved['review_summary_html'] = review_summary(item, reviews, today, change_keys=changes.keys)
        change_answers = changes.unread_answers()
        saved['change_answer_time'] = max((answer.time.timestamp() for answer in change_answers.values()), default=0)
        changes_html = render_item_changes(item, changes, change_card_browser(reading.root) if changes.items else None,
                                           change_answers, members)
        body = details(entry, local_today, secret, reviews, names,
                       visibility, list_answer_ids(item, changes.keys), parking_label=parked_until,
                       schedule=schedule, mark=top_priority_mark(top_priority, members, item), progress=progress,
                       routing=the_list.ListQuestionRouting(members), changes_html=changes_html, change_keys=changes.keys,
                       change_read=change_read_data(change_answers))
        if waiting:
            saved["waiting_details_html"] = body
        if include_detail:
            revision = "action:" + detail_revision(entry, body, secret)
            saved.update(detail_html=body, detail_revision=revision)
    return saved


def _mark_seen_update_read(keeper: staff.StaffId, item: the_list.ListItem,
                           update: the_list.UnreadUpdate | the_list.NoUnreadUpdate) -> None:
    if (item.question_kind is the_list.NoQuestionItem.ORDINARY
            and isinstance(update, the_list.UnreadUpdate) and update == the_list.unread_update(item)):
        try:
            _ = the_list.mark_read(keeper, item.id, source=the_list.PAGE_SOURCE, update=update)
        except (OSError, the_list.ListError):
            pass


def _replay_ask(keeper: staff.StaffId, item: the_list.ListItem, receipt: the_list.QuestionRequestReceipt,
                status: change_page.DeliveryStatus) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    if item.state == the_list.ItemState.CLOSED:
        return change_page.NoMessageDelivery()
    question = next((question for question in item.questions
                     if question.question_id == receipt.question_id and question.answer is None), None)
    if question is None:
        return change_page.NoMessageDelivery()
    target = the_list.list_question_target(keeper, item, question.recipient_id(keeper))
    saved = target.saved(question)
    page = saved.page()
    path = status.path(page, saved.source.row)
    with status.locked():
        view = change_page.question_delivery_view(status, saved)
        attempt = view.attempt
        if not isinstance(attempt, delivery_state.QuestionAttempt):
            return change_page.NoMessageDelivery()
        if isinstance(view, change_page.QuestionSendPermitted) and view.state is not delivery_state.QuestionSendState.FAILED:
            return change_page.ready_and_claim_question(status, path, attempt, saved)
        if isinstance(view, change_page.ResendBlocked):
            status.defer_question(path)
        return change_page.question_envelope(page, attempt)


def _submit_ask(keeper: staff.StaffId, identity: str, request: the_list.PageRequest,
                status: change_page.DeliveryStatus, shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute,
                seen: the_list.UnreadUpdate | the_list.NoUnreadUpdate
                ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Serialize the receipt check and submission of List Ask requests."""
    with exclusive(the_list.folder(keeper) / f".{identity}.ask.lock"):
        item = the_list.load(keeper, identity)
        receipt = next((entry.what for entry in item.log
                        if the_list.is_page_source(entry.source) and isinstance(entry.what, the_list.QuestionRequestReceipt)
                        and entry.what.request.request == request.request), None)
        if receipt is None:
            return the_list.ask_question(keeper, identity, request, status, shown=shown, seen=seen)
        if receipt.request != request:
            raise the_list.ListError("this request already has a different action or words")
        return _replay_ask(keeper, item, receipt, status)


def submit(root: Path, body: str, status: change_page.DeliveryStatus | None = None) -> ListActionSubmission:
    return save_action(root, body, status)[0]


class KeepRepeat(Enum):
    UNCHANGED = "keep the saved repeat rule"


@dataclass(frozen=True)
class SchedulePageAction:
    """The schedule fields submitted with a signed List action."""

    scope: the_list.ScheduleScope
    run_number: int
    words: str
    repeat: str | KeepRepeat
    revision: str = ""

    @classmethod
    def parse(cls, fields: Mapping[str, list[str]]) -> SchedulePageAction:
        scope = the_list.ScheduleScope(fields.get("scope", [""])[0])
        number = fields.get("run", ["0"])[0]
        if re.fullmatch(r"[0-9]{1,10}", number) is None:
            raise question_record.AnswerRefused("use the run shown on the List page")
        words = fields.get("schedule_words", [""])[0].strip()
        if len(words) > 10000:
            raise question_record.AnswerRefused("Use at most 10000 characters for the instruction.")
        revision = fields.get("schedule_revision", [""])[0]
        if revision and re.fullmatch(r"[0-9a-f]{64}", revision) is None:
            raise question_record.AnswerRefused("Use the schedule shown on the List page.")
        return cls(scope, int(number), words, fields["repeat"][0] if "repeat" in fields else KeepRepeat.UNCHANGED,
                   revision)

    def receipt_words(self, action: str, until: str, feedback: str = "") -> str:
        rule = self.repeat if isinstance(self.repeat, str) else None
        fields = (action, self.scope, self.run_number, self.words, rule, until)
        if self.revision or feedback:
            fields = (*fields, self.revision)
        return json.dumps((*fields, feedback) if feedback else fields)


def save_schedule(keeper: staff.StaffId, identity: str, request: str, operation: the_list.ScheduleOperation,
                  until: str, submitted: SchedulePageAction, expected: the_list.ScheduleExpectation,
                  feedback: str = "") -> the_list.ListEdit:
    zone = user_zone()
    edits: the_list.ScheduleChanges = {}
    if until:
        if the_list.ISO_TIME.fullmatch(until) is None or "T" not in until:
            raise question_record.AnswerRefused("Choose a start time with a UTC offset.")
        moment = datetime.fromisoformat(until)
        if moment.utcoffset() is None:
            raise question_record.AnswerRefused("Choose a start time with a UTC offset.")
        edits["start"] = moment.astimezone(zone)
    if submitted.words:
        edits["words"] = submitted.words
    if isinstance(submitted.repeat, str):
        edits["repeat"] = repeat_rule.parse(submitted.repeat) if submitted.repeat else the_list.RemoveRepeat.KEEP_ONE_RUN
    receipt_words = submitted.receipt_words(operation, until, feedback)
    receipt = the_list.PageRequest(request, "park", receipt_words)
    if feedback and operation is the_list.ScheduleOperation.START_NOW:
        edits["start_feedback"] = feedback
    return the_list.save_page_schedule(keeper, identity, operation, edits, scope=submitted.scope, expected=expected,
                                       repeat_zone=zone, receipt=receipt,
                                       action_words=feedback if operation is the_list.ScheduleOperation.REMOVE else "")


def _list_request(fields: dict[str, list[str]]) -> tuple[staff.StaffId, str, str, ListFormRequestPrefix]:
    keeper, identity = staff.StaffId(fields["keeper"][0]), fields["id"][0]
    if re.fullmatch(r"L[1-9]\d*", identity) is None:
        raise question_record.AnswerRefused("the List request does not match this page")
    prefix, retry = ListFormRequestPrefix.parse(fields["request"][0])
    return keeper, identity, prefix.format() + retry, prefix


def _signed_list_request(root: Path, fields: dict[str, list[str]]) -> tuple[staff.StaffId, str, str, ListFormRequestPrefix]:
    keeper, identity, request, prefix = _list_request(fields)
    signed_prefix = prefix.format()
    expected = signed_token(form_secret(root), keeper, identity, signed_prefix)
    token = fields["token"][0].encode()
    if not secrets.compare_digest(token, expected.encode()):
        bootstrap = signed_token(bootstrap_form_secret(root), keeper, identity, signed_prefix)
        if not secrets.compare_digest(token, bootstrap.encode()):
            raise question_record.AnswerRefused("the List token does not match this page")
    return keeper, identity, request, prefix


@dataclass(frozen=True)
class ListActionRequest:
    """Identify one signed action on a List item."""

    keeper: staff.StaffId
    identity: str
    request: str

    @classmethod
    def read(cls, root: Path, fields: dict[str, list[str]]) -> ListActionRequest:
        if not {"keeper", "id", "request", "token"} <= fields.keys() or any(len(values) != 1 for values in fields.values()):
            raise question_record.AnswerRefused("use the form on this page")
        keeper, identity, request, _ = _signed_list_request(root, fields)
        return cls(keeper, identity, request)

    def words_notice(self, *,
                     unprepared: the_list.UnpreparedPriorityWords | the_list.RefuseUnpreparedPriorityWords =
                     the_list.UnpreparedPriorityWords.KEEP_UNKNOWN) -> the_list.PageFeedback | the_list.NoPageRequest:
        return the_list.recover_priority_words(self.keeper, self.identity, self.request, unprepared=unprepared)


def action_words_request(root: Path, fields: dict[str, list[str]]) -> ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Read the delivery saved for a signed List action."""
    address = ListActionRequest.read(root, fields)
    notice = address.words_notice()
    if isinstance(notice, the_list.PageFeedback) and notice.can_deliver():
        return ListFeedbackDelivery(address.keeper, address.identity, notice.request)
    return change_page.NoMessageDelivery()


class WordsRetryPreview(TypedDict):
    words: str
    recipients: tuple[str, ...]


class GoWordsRetryPreview(WordsRetryPreview):
    what: str


class SavedWordsRetry(TypedDict):
    kind: Literal["list", "go", "priority"]
    fields: dict[str, str]
    preview: WordsRetryPreview


def words_preview_members() -> staff.StaffSnapshot:
    """Use recipient IDs if the staff names are unavailable."""
    try:
        return staff.snapshot()
    except staff.StaffUnreadable:
        return staff.StaffSnapshot(())


def list_words_preview(keeper: staff.StaffId, notice: the_list.PageFeedback,
                       members: staff.StaffSnapshot) -> WordsRetryPreview:
    words = notice.words.partition(new_item_dialog.ACTION_WORDS_HEADING)[2]
    recipients = tuple(owner_name(members, recipient) for recipient in notice.recipient_ids(keeper))
    return WordsRetryPreview(words=words, recipients=recipients)


def go_words_preview(entry: go_ledger.GoRecord, members: staff.StaffSnapshot) -> GoWordsRetryPreview:
    unconfirmed = entry.get("words_unconfirmed", ())
    recipients = tuple(owner_name(members, staff.StaffId(recipient)) for recipient, sent in entry["sent"].items()
                       if not sent or recipient in unconfirmed)
    return GoWordsRetryPreview(words=entry.get("feedback", ""), recipients=recipients, what=entry["what"])


def saved_words_retries(root: Path, ledger: Path, fields: dict[str, list[str]]) -> list[SavedWordsRetry]:
    """Return signed retries for the saved words on one List item."""
    if not {"keeper", "id", "request", "token"} <= fields.keys() or any(len(values) != 1 for values in fields.values()):
        raise question_record.AnswerRefused("use the form on this page")
    keeper, identity, _, _ = _signed_list_request(root, fields)
    item = the_list.load(keeper, identity)
    secret = form_secret(root)
    members = words_preview_members()
    retries: list[SavedWordsRetry] = []
    for request, notice in dict(unconfirmed_list_words(item)).items():
        try:
            prefix, _ = ListFormRequestPrefix.parse(request)
        except question_record.AnswerRefused:
            continue
        token = signed_token(secret, keeper, identity, prefix.format())
        kind = "priority" if isinstance(notice.priority, the_list.PriorityWordsRequest) else "list"
        retries.append(SavedWordsRetry(kind=kind, fields=dict(keeper=keeper, id=identity, request=request, token=token),
                                      preview=list_words_preview(keeper, notice, members)))
    for ask in item.asks:
        if not ask.go_id:
            continue
        try:
            entry = go_ledger.read(ledger, ask.go_id)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            print(f"review-links List Go {ask.go_id}: {error}", file=sys.stderr)
            continue
        preview = go_words_preview(entry, members)
        if not preview["words"] or not preview["recipients"]:
            continue
        if (entry["item"], entry["ask"], entry["target"], entry["what"]) != (
                f"{keeper}/{identity}", ask.ask_id, ask.target, ask.what):
            continue
        token = signed_token(secret, keeper, identity, go_ledger.token_prefix(ask.ask_id))
        retries.append(SavedWordsRetry(kind="go", fields=dict(keeper=keeper, id=identity, ask=ask.ask_id,
                                                             token=token, words=preview["words"]), preview=preview))
    return retries


@dataclass(frozen=True)
class RepairFeedbackDelivery(ListFeedbackDelivery):
    """Deliver a saved Not fixed verdict."""


def words_delivery_status(delivery: ListFeedbackDelivery) -> change_page.DeliveryOutcome:
    item = the_list.load(delivery.keeper, delivery.identity)
    notice = the_list.feedback_requests(item).get(delivery.request)
    if notice is not None and notice.state == "sent" and not notice.action_words_unconfirmed:
        return change_page.DeliveryConfirmed()
    if notice is not None and notice.state == "alerted":
        return change_page.FailedDelivery(delivery.request, the_list.folder(delivery.keeper) / f"{item.id}.md",
                                          item.id, "The showrunner was alerted.")
    return change_page.DeliveryUnconfirmed()


_SCHEDULE_FORM_FIELDS = {"scope", "run", "schedule_words", "repeat", "schedule_revision"}


def list_action_fields(body: str) -> dict[str, list[str]]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {"keeper", "id", "request", "token", "action", "words", "until"}
    if (not required <= fields.keys()
            or fields.keys() - required - _SCHEDULE_FORM_FIELDS - {"change_read"}
            or ("change_read" in fields and fields.get("action") != ["read"])
            or any(len(values) != 1 for values in fields.values())):
        raise question_record.AnswerRefused("use the form on this page")
    return fields


def validate_held_action(root: Path, body: str) -> None:
    """Check the token before the server accepts the hold."""
    _ = _signed_list_request(root, list_action_fields(body))


def save_action(root: Path, body: str, status: change_page.DeliveryStatus | None = None, *,
                review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                include_detail: bool = False, accepted_hold: bool = False,
                top_priority: TopPriority = TopPriority.HIDDEN) -> tuple[ListActionSubmission, SavedActionState | None]:
    """Save an item action after the server checks its token."""
    fields = list_action_fields(body)
    keeper, identity, request, prefix = _list_request(fields) if accepted_hold else _signed_list_request(root, fields)
    action, words, until = fields["action"][0], fields["words"][0], fields["until"][0]
    if action == "remove":
        words = words if words.strip() else ""
    elif action in ("read", "park", "unpark", "unschedule", "start-now", "top"):
        words = new_item_dialog.optional_feedback(words)
    elif action != the_list.ReportVerdict.NOT_FIXED:
        words = words.strip()
    if action in ("top", "clear-top") and top_priority is TopPriority.HIDDEN:
        raise question_record.AnswerRefused("this page has no top priority items")
    changed_item: the_list.ListItem | None = None
    removed_tags: list[str] = []
    edits_tags = action in (ListTagAction.ADD, ListTagAction.REMOVE)
    edits_links = action in ("unlink-item", "undo-unlink-item", "link-order", "link-item", "start-delay")
    edits_title = action == "edit-title"
    edits_description = action == "edit-description"
    if action in {"schedule", "unschedule", "start-now", "remove", "park"}:
        submitted = SchedulePageAction.parse(fields)
    else:
        if fields.keys() & _SCHEDULE_FORM_FIELDS:
            raise question_record.AnswerRefused("use the form on this page")
        submitted = SchedulePageAction(the_list.ScheduleScope.UNSPECIFIED, 0, "", KeepRepeat.UNCHANGED)
    if edits_tags:
        tag = the_list.Tag(fields["words"][0])
        if action == ListTagAction.ADD:
            changed_item = the_list.add_tag(keeper, identity, tag, source=the_list.PAGE_SOURCE)
        else:
            # The log identifies this write even if the browser loses the reply.
            source = TagRemoval(request, tag).source_prefix() + secrets.token_hex(16)
            changed_item = the_list.remove_tag(keeper, identity, tag, source=source)
            if changed_item.log and changed_item.log[-1].source == source:
                removed_tags.append(tag.text)
        delivery = change_page.NoMessageDelivery()
    elif edits_title:
        values = cast(object, json.loads(words))
        titles = cast(list[object], values) if isinstance(values, list) else []
        if len(titles) != 2:
            raise question_record.AnswerRefused("Use the title shown on this page.")
        before, title = titles
        if not isinstance(before, str) or not isinstance(title, str):
            raise question_record.AnswerRefused("Use the title shown on this page.")
        changed_item = the_list.save_title(keeper, identity, request, before, title)
        delivery = change_page.NoMessageDelivery()
    elif edits_description:
        values = cast(object, json.loads(words))
        texts = cast(list[object], values) if isinstance(values, list) else []
        if len(texts) != 2:
            raise question_record.AnswerRefused("Use the description shown on this page.")
        before, description = texts
        if not isinstance(before, str) or not isinstance(description, str):
            raise question_record.AnswerRefused("Use the description shown on this page.")
        changed_item = the_list.save_description(keeper, identity, request, before, description.strip())
        delivery = change_page.NoMessageDelivery()
    elif action in ("unlink-item", "undo-unlink-item"):
        changed_item = the_list.save_related_item_action(keeper, identity, the_list.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "link-order":
        changed_item = the_list.save_link_order(keeper, identity, the_list.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "link-item":
        changed_item = the_list.save_link_item(keeper, identity, the_list.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "start-delay":
        changed_item = the_list.save_start_delay(keeper, identity, the_list.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif (kind := work_item_kind(action)) is not None:
        changed_item = the_list.make_work_item(keeper, identity, kind, source=the_list.PAGE_SOURCE)
        delivery = change_page.NoMessageDelivery()
    elif action == "read":
        observed = observed_change_answers(prefix, fields.get("change_read", [""])[0])
        with change_review.linked_answer_read_lock(root):
            read_edit = the_list.mark_read_edit(keeper, identity, source=the_list.PAGE_SOURCE, update=prefix.seen_update,
                page_request=the_list.PageRequest(request, "read", words),
                prepare_linked_read=partial(prepare_linked_changes_read, root, keeper, observed))
        delivery = _with_action_words(keeper, read_edit.item, request,
                                      _notice_delivery(keeper, read_edit.item, request, status or change_page.DeliveryStatus(root)), words)
    else:
        delivery = _submit_action(root, keeper, identity, request, prefix, action, words, until, status, submitted)
    if not include_detail:
        return delivery, None
    try:
        item = changed_item if changed_item is not None else the_list.load(keeper, identity)
        state = action_state(keeper, item, status=status, review_records=review_records,
                             not_fixed_request=request if action == the_list.ReportVerdict.NOT_FIXED else "",
                             include_detail=not (edits_tags or edits_links or edits_title or edits_description),
                             top_priority=top_priority,
                             include_top_band=action == "top" and delivery is not RefusedPriorityWords.NOT_SAVED)
        if edits_tags:
            state["tags"] = [tag.text for tag in item.tags]
            state["removed_tags"] = removed_tags
        if edits_title:
            state["title"] = item.title
            state["title_sort"] = item.title.casefold()
        if edits_description:
            state["description"] = the_list.item_description(item)
            state["description_html"] = description_body_html(item)
        if edits_links:
            state["linked_items_html"] = single_linked_items_html(ListRecord(keeper, item))
    except Exception as error:
        print(f"review-links List saved {identity}: {error}", file=sys.stderr)
        return delivery, None
    return delivery, state


def _submit_action(root: Path, keeper: staff.StaffId, identity: str, request: str,
                   prefix: ListFormRequestPrefix, action: str, words: str, until: str,
                   status: change_page.DeliveryStatus | None, submitted: SchedulePageAction) -> ListActionSubmission:
    run_number = submitted.run_number or repeat_rule.NoNextRun.REMAINING
    expected = the_list.ScheduleExpectation(submitted.revision, run_number)
    if action in the_list.ScheduleOperation:
        operation = the_list.ScheduleOperation(action)
        edit = save_schedule(keeper, identity, request, operation, until, submitted, expected,
                             words if operation is not the_list.ScheduleOperation.EDIT else "")
        return _with_action_words(keeper, edit.item, request, change_page.NoMessageDelivery(),
                                  words if operation is the_list.ScheduleOperation.REMOVE else "")
    if action == "clear-top":
        if prefix.priority is NoSignedPriority.ABSENT or prefix.priority_producer is the_list.LegacyFeedbackRecipient.KEEPER:
            raise question_record.AnswerRefused("Open the item again to clear its top priority.")
        _ = the_list.clear_top_priority(keeper, identity, observed=the_list.ObservedTopPriority(prefix.priority_producer, prefix.priority))
        return change_page.NoMessageDelivery()
    item = the_list.load(keeper, identity)
    if action in (the_list.ReportVerdict.WORKS, the_list.ReportVerdict.NOT_FIXED):
        verdict = the_list.ReportVerdict(action)
        _ = the_list.check_report(keeper, identity, verdict, words, request=request, revision=prefix.repair)
        if verdict is the_list.ReportVerdict.NOT_FIXED:
            return RepairFeedbackDelivery(keeper, identity, request)
        return change_page.NoMessageDelivery()
    if action == "question":
        if item.state is the_list.ItemState.SCHEDULED:
            raise question_record.AnswerRefused("Ask the question after the item starts.")
        status = change_page.DeliveryStatus(root) if status is None else status
        question = _submit_ask(keeper, identity, the_list.PageRequest(request, "question", words), status,
                               prefix.ask_signature, prefix.seen_update)
        if isinstance(question, change_page.MessageDelivery):
            _mark_seen_update_read(keeper, item, prefix.seen_update)
            return ListQuestionDelivery(question, status)
        return question
    if action == "remove":
        one_run = submitted.scope is the_list.ScheduleScope.THIS
        target = f"run {submitted.run_number} of item {item.number}" if one_run else f"item {item.number}"
        saved_words = submitted.receipt_words(action, words) if submitted.scope else words
        recipient = prefix.recipient if item.state is the_list.ItemState.SCHEDULED else the_list.LegacyFeedbackRecipient.KEEPER
        message = f"Studio: nate closed {target}." + (f"\n\n{words}" if words else "")
        receipt = the_list.remove_receipt(item, request)
        if receipt is not the_list.NoPageRequest.ABSENT:
            message = receipt.words
            trimmed = words.strip()
            legacy_words = submitted.receipt_words(action, trimmed) if submitted.scope else trimmed
            if legacy_words == receipt.form_words:
                saved_words = legacy_words
        notice = the_list.PageItemNotice(request, message, "remove", saved_words, recipient=recipient)
        changed = the_list.close(keeper, identity, words or "Closed by nate on the Studio.", source=the_list.PAGE_SOURCE,
                                 notice=notice, schedule_scope=submitted.scope, expected_schedule=expected)
    elif action == "park":
        if until != the_list.ParkUntilDelivered.DELIVERED and the_list.ISO_TIME.fullmatch(until) is None:
            raise question_record.AnswerRefused("choose Until delivered, a parking date, or a time with a UTC offset")
        zone = user_zone()

        def save_park(parked_until: datetime | the_list.ParkUntilDelivered,
                      check_deadline: Callable[[datetime], None] | None = None) -> the_list.ListItem:
            label = parking_notice_label(parked_until, zone)
            saved_words = submitted.receipt_words(action, words) if submitted.scope else words
            previous_recipient = (prefix.recipient if item.state is the_list.ItemState.SCHEDULED
                                  else the_list.LegacyFeedbackRecipient.KEEPER)
            message = f"Studio: nate parked item {item.number} {label}."
            notice = the_list.PageItemNotice(request, message, "park", saved_words, recipient=previous_recipient)
            return the_list.park(keeper, identity, parked_until, source=the_list.PAGE_SOURCE,
                                 notice=notice, check_deadline=check_deadline, action_words=words,
                                 schedule_scope=submitted.scope, expected_schedule=expected)

        changed = (save_park(the_list.ParkUntilDelivered.DELIVERED) if until == the_list.ParkUntilDelivered.DELIVERED
                   else review_actions.save_timed_park(until, zone, save_park, require_offset=len(until) != 10))
    elif action == "unpark":
        notice = the_list.PageItemNotice(request, f"Studio: nate unparked item {item.number}.", "unpark", words)
        changed = the_list.unpark(keeper, identity, source=the_list.PAGE_SOURCE, notice=notice, action_words=words).item
    elif action == "top":
        if not words:
            _ = the_list.make_top_priority(keeper, identity, page_request=request)
            return change_page.NoMessageDelivery()
        saved = the_list.save_priority_words(keeper, identity, request, words)
        if saved.notice.can_deliver():
            outcome = "saved" if isinstance(saved.notice.priority, the_list.PriorityWordsRequest) else "unknown"
            return PriorityWordsDelivery(ListFeedbackDelivery(keeper, identity, saved.notice.request),
                                         saved.new_request, outcome)
        return RefusedPriorityWords.NOT_SAVED
    elif action == "tell" and words and len(words) <= 10000:
        saved = the_list.save_feedback(keeper, identity, the_list.PageFeedback(
            request, words, read_update=prefix.seen_update, recipient=prefix.recipient,
            origin=the_list.PageNoticeOrigin.STUDIO))
        _mark_seen_update_read(keeper, item, saved.read_update)
        return ListFeedbackDelivery(keeper, identity, request) if saved.state == "pending" else change_page.NoMessageDelivery()
    else:
        recipient = keeper if prefix.recipient is the_list.LegacyFeedbackRecipient.KEEPER else prefix.recipient
        raise question_record.AnswerRefused(f"Enter words for {owner_name(staff.snapshot(), recipient)}.")
    delivery = _notice_delivery(keeper, changed, request, status or change_page.DeliveryStatus(root))
    if action == "unpark":
        outcome = (UnparkOutcome(the_list.unpark_no_change_reason(changed, request).value)
                   if request not in the_list.feedback_requests(changed) else UnparkOutcome.CLEARED)
        return _with_action_words(keeper, changed, request, ListUnparkSubmission(outcome, delivery), words)
    return _with_action_words(keeper, changed, request, delivery, words if action == "park" else "")


def _with_action_words(keeper: staff.StaffId, item: the_list.ListItem, request: str,
                       action: ListActionNotice, words: str) -> ListActionSubmission:
    if words and isinstance(notice := the_list.action_words_notice(item, request), the_list.PageFeedback) and notice.can_deliver():
        return ListActionWithWords(action, ListFeedbackDelivery(keeper, item.id, notice.request))
    return action


def _notice_delivery(keeper: staff.StaffId, item: the_list.ListItem, request: str,
                     status: change_page.DeliveryStatus) -> ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Send the notice that an item action saved, if it is still pending."""
    notice = the_list.feedback_requests(item).get(request)
    if notice is None or not notice.can_deliver() or notice.state == "sent":
        return change_page.NoMessageDelivery()
    if notice.action is the_list.ReportVerdict.NOT_FIXED:
        return RepairFeedbackDelivery(keeper, item.id, request)
    if notice.studio_save_notice:
        return review_actions.StudioNoticeDelivery(keeper, item.id, request, status)
    return ListFeedbackDelivery(keeper, item.id, request) if notice.state == "pending" else change_page.NoMessageDelivery()


def alert_showrunners(item: the_list.ListItem, members: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """Find the first showrunner above the item owner without session or document reads."""
    return () if isinstance(item.owner, the_list.UnassignedOwner) else change_page.staff_showrunner(item.owner, members)


def deliver(submission: ListActionSubmission) -> None:
    _ = deliver_with_outcome(submission)


def deliver_scheduled_assignee_copy(keeper: staff.StaffId, identity: str,
                                    draft: new_item_dialog.ScheduledDraftId) -> change_page.DeliveryOutcome:
    """Send the copy saved with the Scheduled item."""
    notice = the_list.feedback_requests(the_list.load(keeper, identity)).get(draft.value)
    if notice is None or notice.action != "scheduled-assignee" or notice.state == "sent":
        return change_page.DeliveryConfirmed()
    return deliver_with_outcome(ListFeedbackDelivery(keeper, identity, draft.value))


def deliver_with_outcome(submission: ListActionSubmission, *, retry_words: bool = False) -> change_page.DeliveryOutcome:
    if isinstance(submission, RefusedPriorityWords):
        return change_page.DeliveryUnconfirmed()
    if isinstance(submission, PriorityWordsDelivery):
        if submission.send_pending:
            return deliver_with_outcome(submission.words)
        return words_delivery_status(submission.words)
    if isinstance(submission, ListActionWithWords):
        original = submission.action
        primary = original.delivery if isinstance(original, ListUnparkSubmission) else original
        if primary == submission.words:
            return deliver_with_outcome(submission.words)
        try:
            _ = deliver_with_outcome(original)
        finally:
            outcome = deliver_with_outcome(submission.words)
        return outcome
    """Send saved List words with the shared retry and alert helpers."""
    delivery = submission.delivery if isinstance(submission, ListUnparkSubmission) else submission
    if isinstance(delivery, change_page.NoMessageDelivery):
        return change_page.DeliveryUnconfirmed()
    if isinstance(delivery, ListQuestionDelivery):
        return change_page.deliver_with_outcome(delivery.delivery, delivery.status)
    unconfirmed = change_page.DeliveryUnconfirmed()
    outcome: change_page.DeliveryOutcome = unconfirmed
    attempted = False

    def send(item: the_list.ListItem, feedback: the_list.PageFeedback) -> the_list.PageFeedback:
        nonlocal outcome, attempted
        settings = conf.read("review_links")
        tries = settings.whole("delivery_tries")
        heading = {the_list.ReportVerdict.NOT_FIXED: "Not fixed",
                   "tell": "nate's words"}.get(feedback.action)
        message = feedback.words
        if heading is not None:
            message = f"{feedback.origin}: {heading} for item {item.number}" + (f"\n{message}" if message else "")
        source = the_list.folder(delivery.keeper) / f"{item.id}.md"
        key = (feedback.priority.delivery_key.value if isinstance(feedback.priority, the_list.PriorityWordsRequest)
               else change_page.review_delivery_key(source, item.id, feedback.request))
        recipients = feedback.recipient_ids(delivery.keeper)
        repair = feedback.action is the_list.ReportVerdict.NOT_FIXED
        attempted = True
        separate_words = feedback.action in ("action-words", "scheduled-assignee")
        pending_recipients: set[staff.StaffId] = set()
        failures = change_page.send_with_retries(change_page.SENDER, recipients, message,
                                                 tries, settings.number("delivery_pause_seconds"), key=key,
                                                 confirm=repair or separate_words or feedback.studio_save_notice,
                                                 pending_recipients=pending_recipients if feedback.carries_action_words else None)
        if any(isinstance(failure, change_page.UnconfirmedDelivery) for failure in failures):
            if isinstance(delivery, review_actions.StudioNoticeDelivery) and feedback.state == "alerted":
                outcome = change_page.FailedDelivery(
                    feedback.request, source, item.id, "The owner did not receive the Studio notice.")
            return feedback
        if isinstance(delivery, review_actions.StudioNoticeDelivery):
            row = f"{item.id}/Studio/{feedback.request}"
            page = change_page.ReviewPage(source, source.parent, (row,), "")
            saved = change_page.MessageDelivery(page, row, recipients, message, feedback.request)
            status = delivery.alert_status
            if failures:
                outcome = change_page.FailedDelivery(feedback.request, source, item.id, failures[-1].error)
                if feedback.state == "alerted":
                    return feedback
                owner = None if isinstance(item.owner, the_list.UnassignedOwner) else item.owner
                alerted = status.alert_studio_failure(saved, failures, tries, item_owner=owner,
                                                      title="List feedback needs attention")
                if alerted:
                    members = staff.snapshot()
                    names = [member.name if (member := members.by_id(target)) else target for target in alerted]
                    return replace(feedback, state="alerted", alerted_to=", ".join(names))
                return feedback
            if status.closeout_path(page, row).exists():
                with status.locked():
                    status.record_result_locked(saved, change_page.NO_FAILED_DELIVERY)
        if not failures:
            if not pending_recipients:
                outcome = change_page.DeliveryConfirmed()
            return replace(feedback, state="sent", alerted_to="", action_words_unconfirmed=bool(pending_recipients))
        outcome = change_page.FailedDelivery(feedback.request, source, item.id, failures[-1].error)
        if feedback.state == "sent":
            return feedback
        owners = tuple(owner for owner in alert_showrunners(item, staff.snapshot()) if owner.id not in recipients)
        reached = change_page.alert_delivery_failures(failures, tries, source=source, row=item.id, message=message,
            recipients=tuple(owner.id for owner in owners), attempt=feedback.request, title="List feedback needs attention")
        if reached and not separate_words:
            return replace(feedback, state="alerted", alerted_to=", ".join(owner.name for owner in owners))
        return feedback
    the_list.deliver_feedback(delivery.keeper, delivery.identity, delivery.request, send, retry_words=retry_words)
    if not attempted:
        item = the_list.load(delivery.keeper, delivery.identity)
        feedback = the_list.feedback_requests(item).get(delivery.request)
        if feedback is not None and (
                feedback.action in ("action-words", "scheduled-assignee", the_list.ReportVerdict.NOT_FIXED)
                or feedback.studio_save_notice
                or feedback.carries_action_words):
            if feedback.state == "sent" and not feedback.action_words_unconfirmed:
                return change_page.DeliveryConfirmed()
            if feedback.state == "alerted" and (feedback.action is the_list.ReportVerdict.NOT_FIXED or feedback.studio_save_notice):
                source = the_list.folder(delivery.keeper) / f"{item.id}.md"
                return change_page.FailedDelivery(feedback.request, source, item.id,
                                                  "The owner or producer did not receive Not fixed.")
    return outcome


def _signed_go(root: Path, body: str) -> tuple[staff.StaffId, str, str, str, str]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {"keeper", "id", "ask", "token", "page"}
    if not required <= fields.keys() <= required | {"words", "delivery-mode", "delivery"} or any(len(values) != 1 for values in fields.values()):
        raise question_record.AnswerRefused("use the Go button on this page")
    keeper = staff.StaffId(fields["keeper"][0])
    identity, ask_id = fields["id"][0], fields["ask"][0]
    if re.fullmatch(r"L[1-9]\d*", identity) is None or the_list.ASK_ID.fullmatch(ask_id) is None:
        raise question_record.AnswerRefused("the Go does not match this page")
    prefix = go_ledger.token_prefix(ask_id)
    token = fields["token"][0].encode()
    if not any(secrets.compare_digest(token, signed_token(secret, keeper, identity, prefix).encode())
               for secret in (form_secret(root), bootstrap_form_secret(root))):
        raise question_record.AnswerRefused("the List token does not match this page")
    return keeper, identity, ask_id, fields["page"][0], new_item_dialog.optional_feedback(fields.get("words", [""])[0])


class GoSavedUnsent(OSError):
    """The List holds the Go, but the server did not send it; the next server start sends it."""


def _remove_unheld_go(ledger: Path, keeper: staff.StaffId, identity: str, go_id: str) -> bool | None:
    """Remove the ledger record only when a read of the item shows that no ask holds this go id.

    Return True when the record is removed and False when an ask holds the go id.
    Return None when the read fails: the record stays, and `check` and `deliver_go` need a closed ask with this go id.
    The caller holds the ledger lock, so no Go click is between its record and its List save.
    """
    try:
        item = the_list.load(keeper, identity)
    except (OSError, ValueError) as error:
        print(f"review-links List Go {identity}: the ledger record stays; the read failed: {error}", file=sys.stderr)
        return None
    if any(ask.go_id == go_id for ask in item.asks):
        return False
    go_ledger.remove(ledger, go_id)
    return True


def save_go(root: Path, ledger: Path, body: str, client: str, *,
            review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK
            ) -> tuple[str, SavedActionState | None]:
    """Write the ledger record, then close the ask with its go id."""
    keeper, identity, ask_id, page, words = _signed_go(root, body)
    with go_ledger.locked(ledger):
        item = the_list.load(keeper, identity)
        previous = next((ask.go_id for ask in item.asks if ask.ask_id == ask_id and ask.go_id), "")
        if words and previous:
            entry = go_ledger.read(ledger, previous)
            if entry.get("feedback") != words:
                raise question_record.AnswerRefused("Retry with the words saved for this ask.")
        else:
            members = staff.snapshot()
            ask = next((ask for ask in the_list.answerable_asks(item, members) if ask.ask_id == ask_id), None)
            target = members.by_id(ask.target) if ask is not None else None
            if ask is None or target is None:
                raise question_record.AnswerRefused("This ask is no longer open.")
            recipients = tuple(dict.fromkeys((target.id, the_list.producer_id(members, "morty"))))
            entry = go_ledger.record(ledger, ask=ask, item=f"{keeper}/{identity}", recipients=recipients, client=client,
                                     page=page, moment=the_list.now(), feedback=words,
                                     target_name=target.name if words else "")
            try:
                item = the_list.give_go(keeper, identity, ask_id, entry["go_id"], source="nate").item
            except the_list.SavedReadFailed as error:
                raise GoSavedUnsent(str(error)) from error
            except BaseException as error:
                if _remove_unheld_go(ledger, keeper, identity, entry["go_id"]) is False:
                    raise GoSavedUnsent(str(error)) from error
                raise
    try:
        state = action_state(keeper, item, review_records=review_records, include_detail=True,
                             top_priority=TopPriority.SHOWN)
    except Exception as error:
        print(f"review-links List Go {identity}: {error}", file=sys.stderr)
        return entry["go_id"], None
    return entry["go_id"], state


def saved_go_words(root: Path, ledger: Path, body: str) -> str:
    """Resolve a signed delivery request for a Go that already saved."""
    keeper, identity, ask_id, _, words = _signed_go(root, body)
    item = the_list.load(keeper, identity)
    go_id = next((ask.go_id for ask in item.asks if ask.ask_id == ask_id and ask.go_id), "")
    if not go_id or not words or go_ledger.read(ledger, go_id).get("feedback") != words:
        raise question_record.AnswerRefused("No saved Go with these words was found.")
    return go_id


def go_words_status(ledger: Path, go_id: str) -> change_page.DeliveryOutcome:
    entry = go_ledger.read(ledger, go_id)
    pending = tuple(recipient for recipient, sent in entry["sent"].items() if not sent)
    if not pending and not entry.get("words_unconfirmed"):
        return change_page.DeliveryConfirmed()
    if any(entry["reported"].get(recipient, False) for recipient in pending):
        return change_page.FailedDelivery(go_id, ledger, entry["item"], "The Go has an undelivered recipient.")
    return change_page.DeliveryUnconfirmed()


def deliver_go(ledger: Path, go_id: str, *, retry_words: bool = False) -> change_page.DeliveryOutcome:
    """Serialize delivery of one Go across browser retries and startup recovery."""
    with go_ledger.delivery_lock(ledger, go_id):
        return _deliver_go(ledger, go_id, retry_words=retry_words)


def _deliver_go(ledger: Path, go_id: str, *, retry_words: bool) -> change_page.DeliveryOutcome:
    """Send the Go to each unsent recipient through the List Tell sender and keep the result in the ledger.

    When the Go moved the item to Working, the producer gets one message with the next step.
    A producer that is a Go recipient gets the Go and the next step together; another producer gets the next step alone.
    A failed send alerts the item's showrunners and adds a "Go not delivered" log line for nate, once per recipient.
    """
    entry = go_ledger.read(ledger, go_id)
    found = go_ledger.closed_ask(entry)
    pending = tuple(staff.StaffId(recipient) for recipient, sent in entry["sent"].items() if not sent)
    words_unconfirmed = entry.get("words_unconfirmed", ())
    retrying_words = tuple(staff.StaffId(recipient) for recipient in words_unconfirmed) if retry_words else ()
    recipients = (*pending, *retrying_words)
    if found is None:
        return change_page.DeliveryUnconfirmed()
    if not recipients:
        return change_page.DeliveryUnconfirmed() if words_unconfirmed else change_page.DeliveryConfirmed()
    keeper, item, ask = found
    members = staff.snapshot()
    target = members.by_id(ask.target)
    settings = conf.read("review_links")
    tries = settings.whole("delivery_tries")
    pause = settings.number("delivery_pause_seconds")
    message = go_ledger.message(item, ask, entry, target.name if target is not None else ask.target)
    source = the_list.folder(keeper) / f"{item.id}.md"
    key = change_page.review_delivery_key(source, item.id, go_id)
    next_step = the_list.go_next_step_request(go_id)
    notice = the_list.feedback_requests(item).get(next_step)
    producer = None if notice is None else notice.recipient_id(keeper)
    with_next_step = producer if notice is not None and (notice.state == "pending" or producer in retrying_words) else None
    pending_words: set[staff.StaffId] = set()

    def send_go(targets: tuple[staff.StaffId, ...], text: str) -> list[change_page.DeliveryFailure]:
        return change_page.send_with_retries(change_page.SENDER, targets, text, tries, pause, key=key,
                                             pending_recipients=pending_words if entry.get("feedback") else None)

    plain = tuple(recipient for recipient in recipients if recipient != with_next_step)
    failures = send_go(plain, message)
    failed = {failure.recipient for failure in failures}
    sent = [recipient for recipient in plain if recipient not in failed]
    if with_next_step is not None and with_next_step in recipients:
        def send(_: the_list.ListItem, saved: the_list.PageFeedback) -> the_list.PageFeedback:
            missed = send_go((with_next_step,), message + "\n" + saved.words)
            failures.extend(missed)
            if missed:
                return saved
            sent.append(with_next_step)
            return replace(saved, state="sent")
        if notice is not None and notice.state == "sent":
            _ = send(item, notice)
        else:
            the_list.deliver_feedback(keeper, item.id, next_step, send)
    go_ledger.mark_sent(ledger, go_id, sent, pending_words)
    if pending and with_next_step is not None and with_next_step not in entry["sent"]:
        deliver(ListFeedbackDelivery(keeper, item.id, next_step))
    # Report each failed recipient to nate once per Go; a resend at a later start reports nothing new.
    new = [failure for failure in failures
           if failure.recipient in pending and not entry["reported"].get(str(failure.recipient), False)]
    if not new:
        if failures:
            return change_page.FailedDelivery(go_id, source, item.id, failures[-1].error)
        if pending_words or not set((*pending, *words_unconfirmed)) <= set(sent):
            return change_page.DeliveryUnconfirmed()
        return change_page.DeliveryConfirmed()
    owners = tuple(owner.id for owner in alert_showrunners(item, members) if owner.id not in pending)
    _ = change_page.alert_delivery_failures(new, tries, source=source, row=item.id, message=message,
                                            recipients=owners, attempt=go_id, title="List Go needs attention")
    reported = tuple(staff.StaffId(failure.recipient) for failure in new if isinstance(failure.recipient, str))
    for recipient in reported:
        _ = the_list.log_go_not_delivered(keeper, item.id, go_id, recipient)
    go_ledger.mark_reported(ledger, go_id, reported)
    return change_page.FailedDelivery(go_id, source, item.id, failures[-1].error)


def recover_goes(ledger: Path) -> None:
    """Retry unsent Go messages and unconfirmed words at server start.

    Remove each record whose item a read shows with no ask that holds its go id.
    """
    for go_id in go_ledger.unsent(ledger):
        try:
            with go_ledger.locked(ledger):
                keeper, _, identity = go_ledger.read(ledger, go_id)["item"].partition("/")
                if _remove_unheld_go(ledger, staff.StaffId(keeper), identity, go_id):
                    continue
            _ = deliver_go(ledger, go_id, retry_words=True)
        except (OSError, ValueError) as error:
            print(f"List Go recovery {go_id}: {error}", file=sys.stderr)


def _go_sends_notice(ledger: Path, keeper: staff.StaffId, feedback: the_list.PageFeedback) -> bool:
    """Find a Go's next-step notice that only the Go path sends: the Go record has its recipient unsent.

    The Go path sends that recipient the Go and the next step in one message.
    """
    go_id = the_list.next_step_go_id(feedback.request)
    if go_id is None:
        return False
    try:
        entry = go_ledger.read(ledger, go_id)
    except (OSError, ValueError):
        return False
    recipient = feedback.recipient_id(keeper)
    return entry["sent"].get(recipient) is False or recipient in entry.get("words_unconfirmed", ())


def recover_pending(ledger: Path, *, send_notice: Callable[[ListFeedbackDelivery], object] = deliver) -> None:
    """Retry pending notices and unconfirmed words at server start."""
    status = change_page.DeliveryStatus(ledger)
    for entry in records(include_closed=True):
        for feedback in the_list.feedback_requests(entry.item).values():
            try:
                if isinstance(feedback.priority, the_list.PriorityWordsRequest) and feedback.priority.save is the_list.PriorityWordsSave.PREPARED:
                    notice = the_list.recover_priority_words(entry.keeper, entry.item.id,
                                                             feedback.request.removesuffix("-words"), wait=True)
                    if not isinstance(notice, the_list.PageFeedback):
                        continue
                    feedback = notice
                if (feedback.can_deliver() and (feedback.state == "pending" or feedback.action_words_unconfirmed
                                                     or feedback.state == "alerted" and feedback.studio_save_notice)
                        and not _go_sends_notice(ledger, entry.keeper, feedback)):
                    if feedback.action_words_unconfirmed:
                        _ = deliver_with_outcome(ListFeedbackDelivery(entry.keeper, entry.item.id, feedback.request), retry_words=True)
                    else:
                        delivery = _notice_delivery(entry.keeper, entry.item, feedback.request, status)
                        if isinstance(delivery, ListFeedbackDelivery):
                            _ = send_notice(delivery)
            except (OSError, ValueError) as error:
                print(f"List feedback recovery {entry.key}: {error}", file=sys.stderr)


def count_link(page: str, place: str, text: str) -> str:
    """Open the count's page through the console navigation."""
    path = f"/{change_page.CONSOLE_FOLDER}/" + console.place_query(page, place)
    return f'<a href="{html.escape(path, quote=True)}" target="_top">{text}</a>'


def list_read_notice(labels: Iterable[str]) -> str:
    unavailable = ', '.join(labels)
    return ('<p data-list-source-failure role="status">Unavailable sources · '
            + html.escape(unavailable) + '. '
            + '<button type="button" data-retry-list-read>Retry</button></p>') if unavailable else ''


def counts_strip() -> str:
    """List 1096 (nate, 2026-12-01): the line under the List shows only the rebuild notices."""
    try:
        machines = rebuild_row.read(conf.path("statusline")).machines
    except console.ITEM_ERRORS:
        machines = ()
    if not machines:
        return ''
    label = "rebuild" if len(machines) == 1 else "rebuilds"
    return ('<aside class="list-counts" aria-label="Waiting on other pages"><span>Waiting on other pages:</span>'
            + '<span class="list-count-chip">'
            + count_link("rebuilds", "/console/rebuilds.html", f'<b>{len(machines)}</b> {label}')
            + '</span></aside>')


def staff_label(members: staff.StaffSnapshot, identity: the_list.ItemOwner) -> str:
    return re.sub(r"(?:-unit)+\Z", "", owner_name(members, identity)) or str(identity)


def staff_order(members: staff.StaffSnapshot, identity: the_list.ItemOwner) -> tuple[str, str]:
    """Order the producer tabs and the org chart columns by the shown name (List 1103)."""
    return staff_label(members, identity).casefold(), str(identity)


def staff_chips(members: staff.StaffSnapshot, identities: Iterable[the_list.ItemOwner],
                counts: Counter[str]) -> list[record_table.Chip]:
    """Build a counted chip for each staff ID, in name order."""
    ordered = sorted(identities, key=lambda identity: staff_order(members, identity))
    return [record_table.Chip("all", "All", counts["all"]),
            *(record_table.Chip(f"staff:{identity}", html.escape(staff_label(members, identity)), counts[f"staff:{identity}"])
              for identity in ordered)]


def read_tag_query(value: str) -> frozenset[str]:
    def reject_constant(token: str) -> None:
        raise ValueError(f"Invalid JSON value: {token}")

    if not value:
        return frozenset()
    try:
        tags = cast(object, json.loads(value, parse_int=float, parse_constant=reject_constant))
    except (ValueError, RecursionError):
        return frozenset()
    if not isinstance(tags, list):
        return frozenset()
    return frozenset(tag for tag in cast(list[object], tags)
                     if isinstance(tag, str) and not the_list.tag_character_error(tag))


@dataclass(frozen=True)
class ListQuery:
    selected: dict[str, str]
    tags: frozenset[str]
    words: str
    keys: frozenset[str]
    item: str
    reveal: bool

    @classmethod
    def read(cls, query: str, items: list[ListRecord], producers: set[the_list.ItemOwner],
             aliases: Mapping[str, str], *, untyped: bool) -> ListQuery:
        """Read the place query. A No type query counts only while an item has no type."""
        fields = {name: values for name, values in parse_qs(query, keep_blank_values=True).items()
                  if name in LIST_QUERY_FIELDS}

        def first(name: str) -> str:
            return fields.get(name, [""])[0]

        raw_show = first("show")
        show_aliases = SHOW_ALIASES.get(raw_show, SHOW_ALIASES["*"])
        show = show_aliases.get(first("state"), show_aliases.get("", raw_show))
        owner = next((value for key in record_table.OWNER_QUERY_KEYS if (value := first(key))), "")
        producer = first("producer")
        keys = frozenset(aliases.get(key, key) for key in fields.get("key", ()))
        linked = first("item")
        item = aliases.get(linked, linked)
        if keys and item:
            if any(entry.key == item for entry in items):
                keys |= {item}
            else:
                keys -= {item}
        kind = first("type")
        return cls({
            "type": kind if kind in TYPE_VALUES or (untyped and kind == NO_TYPE) else "",
            "show": show if show in ListChip and show != ListChip.ALL else "",
            "owner": owner if owner and any(entry.item.owner == owner for entry in items) else "",
            "producer": producer if producer in producers else "",
        }, read_tag_query(first("tag")), first("q"), keys,
                   item, first("reveal") == "1")

    def eligible(self, entry: ListRecord, text: SearchText, search: str, *, parked: bool) -> bool:
        item = entry.item
        if self.keys and entry.key not in self.keys:
            return False
        if search:
            shown_state = primary_mark(item.state, item.marks) or item.state
            search_values = {"number": str(item.number), "ownerName": text.owner, "title": text.title,
                             "state": STATE_SEARCH_TEXT[shown_state],
                             "marks": " ".join(MARK_SEARCH_TEXT[mark] for mark in the_list.ordered_marks(item.marks)),
                             "parkingLabel": PARKED_SEARCH_LABEL if parked else "", "requestWords": text.request}
            if not (any(re.sub(pattern, "", search) in search_values[field]
                        for field, pattern in SEARCH_FIELDS.items() if pattern)
                    or fuzzy_search.matches(search, search_values.values())):
                return False
        return True

    def reveals(self, entry: ListRecord, open_question: bool) -> bool:
        if self.item != entry.key:
            return False
        values = {"openQuestion": str(open_question).lower()}
        return self.reveal or any(values[field] == value for field, value in LINK_REVEAL_FIELDS)


TOP_LABEL = '<span class="list-top-label">' + TOP_FLAG + 'Top priority</span>'
NO_TOP_ITEM = ('<div class="list-top-what"><b>No top priority item</b>'
               + '<div class="list-top-next">Open an item and click "Make top priority".</div></div>')
SELECTED_PRODUCER = 'data-selected-producer'


def top_band(value: str, content: str) -> str:
    return (f'<section class="list-top-band" data-top-band="{html.escape(value, quote=True)}" aria-label="Top priority">'
            + TOP_LABEL + content + '</section>')


def css_string(value: str) -> str:
    """Quote a value for a CSS attribute selector; a hex escape keeps every other character literal."""
    return '"' + "".join(char if char.isascii() and (char.isalnum() or char in "-_:") else f"\\{ord(char):x} "
                         for char in value) + '"'


def top_item_band(entry: ListRecord, today: datetime, names: staff_names.StaffNames) -> str:
    item = entry.item
    return top_band(f"staff:{item.producer}", '<div class="list-top-what">'
                    + titled_item_link(entry)
                    + '<div class="list-top-next">' + field_html("next_step", item.next_step, today, names)
                    + '</div></div>'
                    + '<div class="list-top-meta">' + item_state_badges(item)
                    + '<small>ETA ' + html.escape(eta_cell_text(item.eta, today)) + '</small></div>')


def top_band_rules(producers: Iterable[the_list.ItemOwner]) -> str:
    """Keep the Producer tab rules in place when a priority changes."""
    empty = '[data-top-band="none"]'
    rules = ['.list-top-band{display:none}',
             f'[data-list][{SELECTED_PRODUCER}]:not([{SELECTED_PRODUCER}="all"]) '
             + f'>.list-top-bands>{empty}{{display:flex}}']
    for producer in sorted(producers):
        value = css_string(f"staff:{producer}")
        band = f'[data-list][{SELECTED_PRODUCER}={value}]>.list-top-bands>[data-top-band={value}]'
        rules.extend((f'{band}{{display:flex}}', f'{band}~{empty}{{display:none}}'))
    return ''.join(rules)


def top_bands(top_items: Iterable[ListRecord], today: datetime, names: staff_names.StaffNames,
              producers: Iterable[the_list.ItemOwner]) -> str:
    """Show the band of the selected Producer tab."""
    bands = (top_item_band(entry, today, names) for entry in sorted(top_items, key=lambda entry: entry.item.producer))
    return ('<div class="list-top-bands"><style>' + top_band_rules(producers) + '</style>'
            + ''.join(bands) + top_band("none", NO_TOP_ITEM) + '</div>')


def owner_displays(names: staff_names.StaffNames) -> Callable[[the_list.ItemOwner], tuple[str, str, str]]:
    """Give the owner cell, sort text and search text, read once for each owner."""
    @cache
    def owner_display(identity: the_list.ItemOwner) -> tuple[str, str, str]:
        owner = owner_name(names.members, identity)
        cell = ('<span class="list-owner-name">' + '<wbr>'.join(
            f'<span>{names.html(identity, part[0])}</span>' for part in re.finditer(r"[^-]*-|[^-]+", owner)) + '</span>')
        return cell, owner.casefold(), normalize_search_text(owner)
    return owner_display


def closed_entries(snapshot: list[ListRecord]) -> list[ListRecord]:
    """Find the Closed items. A closed question stays open until nate reads its answer."""
    return [entry for entry in snapshot if entry.item.state is the_list.ItemState.CLOSED
            and not (isinstance(entry.item.native_question, the_list.NativeQuestionItem)
                     and the_list.unread_answer_ids(entry.item))]


def closed_search_text(entry: ListRecord,
                       owner_display: Callable[[the_list.ItemOwner], tuple[str, str, str]]) -> SearchText:
    return SearchText(owner_display(entry.item.owner)[2], normalize_search_text(entry.item.title),
                      normalize_search_text(request_search_words(entry.item)))


def closed_filter_rows(closed: list[ListRecord],
                       owner_display: Callable[[the_list.ItemOwner], tuple[str, str, str]]) -> str:
    """Give the filter values of the Closed rows, so the first paint counts them before they load."""
    rows: list[dict[str, str]] = []
    for entry in closed:
        item, text = entry.item, closed_search_text(entry, owner_display)
        row = {"key": entry.key, "number": str(item.number), "owner": record_table.identity_value(str(item.owner)),
               "producer": record_table.identity_value(item.producer), "itemType": type_value(the_list.item_type(item)),
               "state": item.state.value, "parked": "false", "title": text.title, "ownerName": text.owner,
               "requestWords": text.request}
        if item.tags:
            row["tags"] = json.dumps([tag.text for tag in item.tags], ensure_ascii=False)
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def closed_version(filter_rows: str, today: datetime) -> str:
    """Change when the Closed items or the day change, so a refresh keeps the rows it already read."""
    return hashlib.sha256(f"{today.date()}\n{filter_rows}".encode()).hexdigest()[:24]


def closed_row(entry: ListRecord, index: int, *, names: staff_names.StaffNames, today: datetime, secret: str,
               linked_records: Mapping[tuple[Path, int], ListRecord],
               selected_tags: frozenset[str],
               owner_display: Callable[[the_list.ItemOwner], tuple[str, str, str]], links: ListLinks) -> str:
    owner_cell, owner_sort, _ = owner_display(entry.item.owner)
    return item_rows(
        entry, names, today, CLOSED_ROW_ORDER + index, secret, {}, owner_cell=owner_cell, owner_sort=owner_sort,
        search_text=closed_search_text(entry, owner_display), parked=False, open_question=False, open_ask=False,
        visibility=the_list.QuestionAttention(), unread_answers=frozenset(), schedule=the_list.NoSchedule.UNSET,
        mark=TopPriorityMark.HIDDEN, selected_tags=selected_tags, hidden=True,
        linked_records=linked_records, links=links, chip=ListChip.CLOSED)


def list_routing(members: staff.StaffSnapshot, settings: conf.ConfigRead) -> the_list.ListQuestionRouting:
    seconds = settings.number("page_refresh_seconds")
    availability_seconds = settings.value("list.producer_availability_seconds", float, default=seconds)
    return the_list.ListQuestionRouting(
        members, check_available=partial(_list_producer_availability.check, max_age=availability_seconds))


def render_closed_rows(root: Path) -> bytes:
    """Render the Closed rows that the page reads after its first paint."""
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    snapshot = records(include_closed=True)
    targets = {(the_list.list_folder_identity(entry.keeper), number)
               for entry in snapshot if entry.item.related_to for number in entry.item.related_to}
    linked_records = {key: entry for entry in snapshot
                      if targets and (key := the_list.destination_key(entry.destination)) in targets}
    today = datetime.now(user_zone())
    secret = form_secret(root)
    owner_display = owner_displays(names)
    folder_links = ListLinks.of_records(snapshot)
    return ''.join(closed_row(entry, index, names=names, today=today, secret=secret,
                              linked_records=linked_records, selected_tags=frozenset(), owner_display=owner_display,
                              links=folder_links.get(the_list.list_folder_identity(entry.keeper), NO_LINKS))
                   for index, entry in enumerate(closed_entries(snapshot))).encode()


TOP_ITEM_BAND_TEMPLATE = top_band("none", '<div class="list-top-what">'
    + '<a data-record-jump></a><div class="list-top-next"></div></div>'
    + '<div class="list-top-meta"><small></small></div>')


@record_store.shared_record_folders()
def render(root: Path, *, include_counts: bool = True, defer_counts: bool = False,
           status: change_page.DeliveryStatus | Literal["standalone"] = "standalone",
           review_records: ReviewRecords | LinkedReviewRead = LinkedReviewRead.FROM_DISK, query: str = "",
           inline_item: ListRecord | None = None) -> bytes:
    started, read_at = time.perf_counter(), time.time()
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    folder_aliases: dict[Path, list[staff.StaffId]] = {}
    failures = record_store.RecordReadFailures()
    snapshot = (records(include_closed=True, sources=failures, aliases=folder_aliases)
                if inline_item is None else [inline_item])
    shared_folders = {keeper: keepers for keepers in folder_aliases.values() if len(keepers) > 1
                      for keeper in keepers}
    aliases = {f"{alias}/{entry.item.id}": entry.key for entry in snapshot
               for alias in shared_folders.get(entry.keeper, ()) if alias != entry.keeper}
    closed = closed_entries(snapshot) if inline_item is None else []
    hidden_closed_keys = {entry.key for entry in closed}
    items = [entry for entry in snapshot if entry.key not in hidden_closed_keys]
    targets = {(the_list.list_folder_identity(entry.keeper), number)
               for entry in snapshot for number in linked_numbers(entry.item)}
    folder_links = ListLinks.of_records(snapshot)
    linked_records = {key: entry for entry in snapshot
                      if targets and (key := the_list.destination_key(entry.destination)) in targets}
    if inline_item is not None:
        folder_links[the_list.list_folder_identity(inline_item.keeper)] = ListLinks.loaded(inline_item.keeper)
        linked_records = related_records(inline_item)
    if status == "standalone":
        status = change_page.DeliveryStatus(root)
    reviews: ReviewDisplay = {}
    review_links_unavailable = False
    review_sources = review_items.ReviewSourceStamps(review_save_bug.file_source_failure)
    if any(review_detail_keys(entry.item) for entry in items):
        try:
            reviews = (review_records if review_records is LinkedReviewRead.AFTER_RENDER
                       else linked_reviews(root, members, review_records, (entry.item for entry in items),
                                           defer_missing=include_counts and defer_counts, sources=review_sources))
        except (OSError, ValueError, change_review.ChangeReviewError):
            review_links_unavailable = True
            reviews = LinkedReviewRead.AFTER_RENDER
    zone = user_zone()
    today = datetime.fromtimestamp(read_at, zone)
    ordered_items = [(entry, the_list.parking_active(entry.item.parked_until, today),
                      schedule_display(entry.item)) for entry in items]
    def row_order(row: tuple[ListRecord, bool, DisplayedSchedule]) -> tuple[int, float]:
        entry, parked, schedule = row
        if isinstance(schedule, the_list.NoSchedule):
            return int(parked), 0
        eta, _ = displayed_work(entry.item, schedule)
        return (2, eta.timestamp()) if isinstance(eta, datetime) else (3, 0)

    ordered_items.sort(key=row_order)
    park_deadline = min((deadline.timestamp() for entry, parked, _ in ordered_items
                         if parked and isinstance(deadline := entry.item.parked_until, datetime)), default=None)
    deadline_attr = f' data-park-deadline="{park_deadline}"' if park_deadline is not None else ''
    secret = form_secret(root)
    producers = studio_page.producer_ids(members, (entry.item.producer for entry in (*items, *closed)))
    untyped = any(isinstance(the_list.item_type(entry.item), the_list.NoItemType) for entry in (*items, *closed))
    selection = ListQuery.read(query, items, producers, aliases, untyped=untyped)
    chip_totals: dict[str, Counter[str]] = {facet.name: Counter() for facet in FILTER_FACETS}
    tag_totals: Counter[str] = Counter()
    tag_all_count = 0
    tag_selected_count = 0
    search = normalize_search_text(selection.words.strip(QUERY_WHITESPACE))
    owners: set[the_list.ItemOwner] = set()
    rows: list[str] = []
    linked_row = ''
    deferred_links = False
    shown = 0
    top_items: list[ListRecord] = []
    settings = conf.read("review_links")
    changes = review_page.read_linked_changes(root, {key for entry in items for key in entry.item.reviews}, members, zone=zone)
    seconds = settings.number("page_refresh_seconds")

    owner_display = owner_displays(names)

    for index, (entry, parked, schedule) in enumerate(ordered_items):
        owners.add(entry.item.owner)
        mark = top_priority_mark(TopPriority.SHOWN, members, entry.item)
        if mark is TopPriorityMark.TOP_ITEM:
            top_items.append(entry)
        open_question = entry.item.state != the_list.ItemState.CLOSED and the_list.has_open_question(entry.item)
        visibility = (the_list.question_visibility(entry.keeper, entry.item, status) if open_question
                      else the_list.QuestionAttention())
        linked_changes = item_changes(entry, changes)
        change_answers = linked_changes.unread_answers()
        change_unread = max((answer.time for answer in change_answers.values()), default=None)
        change_keys = linked_changes.keys
        unread_answers = list_answer_ids(entry.item, change_keys)
        open_ask = bool(the_list.answerable_asks(entry.item, members))
        asked_after_park = parked and the_list.asked_after_park(entry.item)
        chip = list_chip(entry.item.state, parked=parked and not asked_after_park,
                         unread_answer=bool(unread_answers) or change_unread is not None, open_ask=open_ask,
                         question=is_question(entry.item), open_followup=the_list.has_open_followup(entry.item),
                         marks=entry.item.marks)
        owner_cell, owner_sort, owner_search = owner_display(entry.item.owner)
        search_text = SearchText(owner_search, normalize_search_text(entry.item.title),
                                 normalize_search_text(request_search_words(entry.item)))
        tags = {tag.text for tag in entry.item.tags}
        matches_tags = selection.tags <= tags
        matches_other_filters = selection.eligible(entry, search_text, search, parked=parked) and record_table.count_filter_row(
            FILTER_FACETS, {"itemType": type_value(the_list.item_type(entry.item)), "chip": chip,
                            "owner": entry.item.owner, "producer": entry.item.producer},
            selection.selected, chip_totals, staff_filters=STAFF_FILTERS, count_eligible=matches_tags)
        tag_all_count += matches_other_filters
        tag_selected_count += matches_other_filters and matches_tags
        for tag in tags:
            tag_totals[tag] += matches_other_filters
        visible = matches_other_filters and matches_tags
        linked = not visible and selection.reveals(entry, open_question)
        shown += visible
        row_reviews = reviews
        detail_keys = review_detail_keys(entry.item, change_keys=change_keys)
        if detail_keys and (
            reviews is LinkedReviewRead.AFTER_RENDER
            or (include_counts and defer_counts and review_records is not LinkedReviewRead.FROM_DISK
                and any(key not in reviews for key in detail_keys))
        ):
            row_reviews = LinkedReviewRead.AFTER_RENDER
            deferred_links = True
        row = item_rows(entry, names, today, index, secret, row_reviews, owner_cell=owner_cell, owner_sort=owner_sort,
                        search_text=search_text, parked=parked, asked_after_park=asked_after_park,
                        open_question=open_question, open_ask=open_ask, visibility=visibility,
                        unread_answers=unread_answers, schedule=schedule, mark=mark, selected_tags=selection.tags,
                        hidden=not (visible or linked), linked_records=linked_records,
                        links=folder_links.get(the_list.list_folder_identity(entry.keeper), NO_LINKS),
                        change_keys=change_keys, change_unread=change_unread,
                        change_read=change_read_data(change_answers), change_versions=linked_changes.items, chip=chip)
        if linked:
            linked_row = row
        else:
            rows.append(row)
    # The Closed rows load after the first paint, but All, Closed and the other filters count them now.
    # Item 1009: with the Settings switch off, the Studio hides closed items and counts none.
    show_closed = inline_item is not None or settings_page.studio_shows_closed(root)
    for index, entry in enumerate(closed):
        owners.add(entry.item.owner)
        tags = {tag.text for tag in entry.item.tags}
        matches_tags = selection.tags <= tags
        counted = show_closed and selection.eligible(entry, closed_search_text(entry, owner_display), search, parked=False) and (
            record_table.count_filter_row(
                FILTER_FACETS, {"itemType": type_value(the_list.item_type(entry.item)), "chip": ListChip.CLOSED,
                                "owner": entry.item.owner, "producer": entry.item.producer},
                selection.selected, chip_totals, staff_filters=STAFF_FILTERS, count_eligible=matches_tags))
        tag_all_count += counted
        tag_selected_count += counted and matches_tags
        for tag in tags:
            tag_totals[tag] += counted
        # A Related to link opens its closed item before the Closed rows load.
        if the_list.destination_key(entry.destination) in linked_records:
            rows.append(closed_row(entry, index, names=names, today=today, secret=secret,
                                   linked_records=linked_records, selected_tags=selection.tags,
                                   owner_display=owner_display,
                                   links=folder_links.get(the_list.list_folder_identity(entry.keeper), NO_LINKS)))
    closed_rows = closed_filter_rows(closed, owner_display)
    shows = show_chips(chip_totals["show"], item_type=selection.selected["type"], show=selection.selected["show"],
                       show_closed=show_closed)
    owner_chips = staff_chips(members, owners, chip_totals["owner"])
    producer_chips = staff_chips(members, producers, chip_totals["producer"])
    owner_selected = f'staff:{selection.selected["owner"]}' if selection.selected["owner"] else "all"
    producer_selected = f'staff:{selection.selected["producer"]}' if selection.selected["producer"] else "all"
    # With the switch off, the Closed chip is gone, so a Closed selection shows All.
    hidden_show = not show_closed and selection.selected["show"] == ListChip.CLOSED
    show_selected = "all" if hidden_show else selection.selected["show"] or "all"
    words = selection.words
    hide_empty = ' hidden' if shown or not query else ''
    hide_link = '' if linked_row else ' hidden'
    producer_label = FIELD_LABELS["producer"]
    producer_color = names.label_color("producer")
    headers = ''.join(
        f'<th scope="col" aria-sort="none"{" data-list-producer" if label == producer_label else ""}>'
        + f'<button type="button" id="list-sort-{index}" data-sort="{index}">{label}'
        + '<span data-sort-mark aria-hidden="true"></span></button></th>' for index, label in enumerate(SORTED_HEADERS)
    ) + f'<th scope="col">{HEADERS[-1]}</th>'
    colored_producer = names.role_label("producer", producer_label)
    linked_headers = ''.join(f'<th scope="col">{colored_producer if label == producer_label else label}</th>'
                             for label in HEADERS)
    # List 1088: the Item column takes the room; the number, names, ETA and tags stay narrow.
    columns = ('<colgroup><col class="list-number-column"><col class="list-owner-column"><col class="list-producer-column">'
               '<col><col class="list-state-column"><col class="list-next-step-column"><col class="list-eta-column">'
               '<col class="list-tags-column"></colgroup>')
    request_timeout = settings.whole("page_request_timeout_seconds")
    undo_seconds = settings_page.undo_seconds(root, settings)
    delivery_window = record_table.delivery_window_seconds(settings)
    park_retry = settings.number("frame_retry_seconds")
    card_motion = page_frame.CardMotion.read(settings)
    parking = html.escape(json.dumps(record_table.park_settings(settings)), quote=True)
    log_max_height = record_table.log_max_height_rem(settings)
    producer_property = f';--producer-label-color:{producer_color.css}' if isinstance(producer_color, accounts.StaffRoleColor) else ''
    counts = ''
    if include_counts:
        if defer_counts:
            counts_query = COUNTS_AND_LINKS_QUERY if deferred_links else COUNTS_QUERY
            counts = f'<div data-list-counts-url="{studio_page.PAGE_PATH}?{html.escape(counts_query)}"></div>'
        else:
            counts = counts_strip()
    unavailable = [f'List record {path.name}' for path in sorted(failures.unavailable)]
    if review_links_unavailable or review_sources.notices:
        unavailable.append('linked Review records')
    read_status = list_read_notice(unavailable)
    # The filter box and the count stay in the frozen top beside the picture tabs.
    frozen_controls = (studio_page.tabs(producer_chips, producer_selected) + '<div class="studio-side">'
                       + record_table.words_box('list-search', 'Filter by number, owner, item or state', value=words)
                       + '<div data-list-count role="status" aria-live="polite"></div></div>')
    inline_style = INLINE_ITEM_STYLE if inline_item is not None else ""
    content = (STYLE + studio_page.STYLE + inline_style + page_frame.item_type_symbols() + TITLE_EDITOR_TEMPLATE
               + '<p data-review-refresh-error role="status" hidden></p>'
               + f'<div data-list data-list-path="{studio_page.PAGE_PATH}" data-refresh-seconds="{seconds}"'
               + (' data-inline-list-item' if inline_item is not None else '')
               + f' {SELECTED_PRODUCER}="{html.escape(producer_selected, quote=True)}"'
               + f' data-zone="{html.escape(zone.key, quote=True)}"'
               + f' data-request-timeout-seconds="{request_timeout}" data-delivery-window-seconds="{delivery_window}"'
               + f' data-park-retry-seconds="{park_retry}"' + deadline_attr
               + f' data-undo-seconds="{undo_seconds}"'
               + f' data-undo-enabled="{str(undo_seconds > 0).lower()}"'
               + f' data-tag-undo-seconds="{undo_seconds}"'
               + f' {card_motion.attributes()}'
               + f' data-item-aliases="{html.escape(json.dumps(aliases), quote=True)}"'
               + f' data-show-closed="{str(show_closed).lower()}"'
               + f' data-closed-rows="{html.escape(closed_rows, quote=True)}"'
               + f' data-closed-version="{closed_version(closed_rows, today)}"'
               + (f' data-closed-rows-url="{studio_page.PAGE_PATH}?{CLOSED_ROWS_QUERY}"' if inline_item is None else '')
               + f' data-parking="{parking}" style="--list-log-max-height:{log_max_height}rem{producer_property}">'
               + page_frame.title(studio_page.TITLE, "studio", SCRIPT_VERSION, frozen_controls=frozen_controls,
                                  status_companion=studio_page.view_switch())
               + '<div data-record-filters>'
               + filter_line(owner_chips, owner_selected, tag_totals, tag_all_count, selection.tags,
                             tag_selected_count)
               + record_table.chip_row('Type', type_chips(chip_totals["type"], untyped=untyped), selection.selected["type"] or "all")
               + '<div class="list-show-filter"><div class="list-show-controls">' + record_table.chip_row('Show', shows, show_selected)
               + '</div>'
               + '<p data-hidden-action-status role="status" hidden></p></div></div>'
               + top_bands(top_items, today, names, producers) + read_status
               + '<p data-list-linked-read-failure role="status" hidden>Linked Review records are unavailable. '
               + '<button type="button" data-retry-linked-read>Retry</button></p>'
               + '<template data-top-item-band>' + TOP_ITEM_BAND_TEMPLATE + '</template>'
               + f'<template data-top-item-mark><span {TOP_ITEM_MARK_LABEL}>' + TOP_FLAG + '</span></template>'
               + '<p data-missing-item role="status" hidden></p>'
               + '<template data-producer-answering-template>' + producer_answering_note(names) + '</template>'
               + '<div class="list-table">' + studio_page.LIST_TABLE_START + columns + '<thead><tr>' + headers + '</tr></thead>'
               + ''.join(rows) + '</table>'
               + f'<p data-empty{hide_empty}>No items in this view.</p></div>'
               + f'<section data-linked-item{hide_link}><h2 id="list-linked-heading">Linked item outside filters</h2>'
               + '<div class="list-table"><table aria-labelledby="list-linked-heading">' + columns
               + '<thead><tr>' + linked_headers + '</tr></thead>' + linked_row + '</table></div></section>'
               + counts + '</div>' + studio_page.LIST_END + studio_page.ORG_VIEW
               + DIALOGS + SCHEDULE_TEMPLATES + '<script>' + SCRIPT + '</script>')
    return page_frame.rendered(change_page.document(content, studio_page.TITLE), started, read_at)


INLINE_ITEM_STYLE = """<style>
:root,body{background:transparent}
main{max-width:none;margin:0;padding:0}
[data-list]>.page-top,[data-list]>[data-record-filters],[data-list]>.list-top-band,
[data-list]>.list-table thead,[data-list]>.list-table .list-row{display:none}
[data-list]>.list-table{margin:0}
</style>"""


DIALOGS = (tag_templates() + VALUE_PICKER_TEMPLATE + OPEN_TAG_EDITOR_TEMPLATE
           + '<div id="list-tag-notices" aria-live="polite"></div>'
           + page_frame.CONSOLE_DIALOG_ASSETS
           + '<dialog data-list-review-dialog aria-labelledby="list-review-title">'
           + '<header class="list-review-heading"><h2 id="list-review-title"></h2>'
           + '<button class="list-review-close" type="button" data-close autofocus>Close</button></header>'
           + '<div class="list-table" data-list-linked-overlay hidden></div>'
           + '<div data-list-card-undo aria-live="polite"></div></dialog>'
           + record_table.render_inline_detail())

SCHEDULE_TEMPLATES = """
<template id="list-custom-repeat">
<dialog class="list-schedule-dialog" aria-label="Custom recurrence" data-custom-repeat>
<h3>Custom recurrence</h3>
<div class="list-repeat-line">
<label>Repeat every <input data-repeat-interval type="number" min="1" max="2147483647" value="1"></label>
<select data-repeat-frequency aria-label="Repeat unit">
<option value="DAILY">day</option><option value="WEEKLY">week</option>
<option value="MONTHLY">month</option><option value="YEARLY">year</option>
</select>
</div>
<div data-repeat-week class="list-repeat-line" role="group" aria-label="Repeat on" hidden>
<span>Repeat on</span>
""" + ''.join(
    f'<button type="button" data-weekday="{day}" aria-label="{day.name.title()}" aria-pressed="false">'
    + day.name[0] + '</button>'
    for day in (repeat_rule.Weekday.SUNDAY, *tuple(repeat_rule.Weekday)[:6])
) + """
</div>
<label data-repeat-month hidden>Repeat on
<select data-repeat-month-day><option value="date"></option><option value="weekday"></option></select></label>
<fieldset><legend>Ends</legend>
<label><input type="radio" name="repeat-end" value="never" checked> Never</label>
<div class="list-repeat-line">
<label><input type="radio" name="repeat-end" value="date"> On a date</label>
<input type="date" aria-label="End date" data-repeat-end-date>
</div>
<div class="list-repeat-line">
<label><input type="radio" name="repeat-end" value="count"> After</label>
<label><input type="number" min="1" max="2147483647" value="13" data-repeat-count aria-label="Occurrences"> occurrences</label>
</div>
</fieldset>
<p role="status" data-repeat-start-status></p>
<p role="status" data-dialog-status></p>
<div class="list-repeat-buttons"><button type="button" data-change-start hidden>Change start date</button>
<button type="button" data-cancel>Cancel</button>
<button type="button" class="primary" data-done>Done</button></div>
</dialog></template>
<template id="list-repeat-scope">
<dialog class="list-schedule-dialog" aria-labelledby="list-scope-title">
<h3 id="list-scope-title">Change the repeated item</h3>
<fieldset aria-label="Which runs">
<label data-scope-this><input type="radio" name="scope-choice" value="this"> This run</label>
<label data-scope-following><input type="radio" name="scope-choice" value="following"> This and following runs</label>
<label><input type="radio" name="scope-choice" value="all"> All runs</label>
</fieldset>
<p data-scope-rule hidden>To change the repeat rule, select future runs or all runs.</p>
<p id="list-scope-park" data-scope-park hidden>Parking applies to the item.</p>
<div class="list-repeat-buttons"><button type="button" data-cancel>Cancel</button>
<button type="button" class="primary" data-done>OK</button></div>
</dialog></template>
"""


TAG_STYLE = """
.list-filter-line>div{align-items:center;gap:8px}
.list-picker{position:relative;max-width:100%}
.list-picker-pill{display:inline-flex;align-items:center;max-width:100%;box-sizing:border-box;min-height:28px;
border:1px solid var(--line);border-radius:999px;background:var(--card)}
.list-picker-pill:hover{border-color:var(--ink-3)}
.list-picker-pill button{display:inline-flex;align-items:center;gap:6px;min-width:0;margin:0;padding:3px 10px;
border:0;border-radius:999px;background:none;color:inherit;font:inherit;font-size:13px;line-height:1.35;cursor:pointer}
.list-picker-pill [data-picker-value]{overflow-wrap:anywhere}
.list-picker-pill b{font-variant-numeric:tabular-nums}
.list-picker-name,.list-picker-caret,[data-picker-clear]{color:var(--ink-2)}
.list-picker-caret{font-size:11px}
[data-picker-selected] .list-picker-caret{display:none}
[data-picker-selected] .list-picker-pill{background:var(--filter-selected-bg);border-color:var(--filter-selected-ink);
color:var(--filter-selected-ink)}
[data-picker-selected] :is(.list-picker-name,[data-picker-clear]){color:inherit}
.list-picker-pill [data-picker-open]+[data-picker-clear]{padding-inline:2px 10px}
.list-picker-pill [data-picker-clear][hidden]{display:none}
.list-picker-pill:has([aria-expanded=true]){border-color:var(--accent)}
.list-picker-pop{position:absolute;z-index:20;top:calc(100% + 6px);left:0;box-sizing:border-box;
width:min(39rem,calc(100vw - 32px));padding:8px;border:1px solid var(--line);border-radius:10px;
background:var(--card);box-shadow:0 10px 28px rgba(0,0,0,.5)}
.list-picker-pop[hidden]{display:none}
.list-picker-pop [data-picker-input]{box-sizing:border-box;width:100%;margin:0 0 8px;padding:5px 9px;font:inherit;
font-size:13px;border:1px solid var(--accent);border-radius:8px;background:var(--bg);color:var(--ink)}
.list-picker-pop .record-filter-row{display:block;margin:0}
.list-picker-pop .record-filter-row>span{display:none}
.list-picker-pop #list-tag{display:block}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]){display:grid;grid-template-columns:repeat(auto-fill,minmax(11rem,1fr));
gap:2px 10px;max-height:min(60vh,24rem);overflow:auto}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) button{display:flex;align-items:baseline;gap:10px;min-height:28px;
margin:0;padding:4px 8px;border:0;border-radius:6px;background:none;color:var(--ink);font-size:13px;text-align:start}
.list-picker-pop [data-tag-filter-chips] [data-tag-empty]:not([aria-pressed=true]){opacity:.6}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) button:hover{background:color-mix(in srgb,var(--ink) 8%,transparent)}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) button b{margin-inline-start:auto;color:var(--ink-2);font-weight:600}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) button[aria-pressed=true]{background:var(--filter-selected-bg);
color:var(--filter-selected-ink)}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) button[aria-pressed=true] b{color:inherit}
.list-picker-pop :is(#list-owner,[data-tag-filter-chips]) [data-picker-miss]{display:none}
.list-tag-controls,.list-row-tags,.list-tag-filter,
[data-tag-filter-chips],[data-tag-editor-chips],[data-tag-undo-slot]{
display:flex;flex-wrap:wrap;align-items:center;gap:6px;min-width:0;max-width:100%}
[data-tag-editor-chips]:empty,[data-tag-undo-slot]:empty{display:none}
.list-row-tags:not(:empty){margin-top:4px}
.list-tag-filter{min-height:36px}
.list-tag-chip,.list-tag-field input{
box-sizing:border-box;padding:3px 8px;font:inherit;font-size:13px;line-height:1.35;
border:1px solid var(--line);background:var(--card);color:var(--ink);max-width:100%}
.list-tag-chip{display:inline-flex;align-items:center;gap:6px;margin:0;min-height:26px;
border-radius:999px;overflow-wrap:anywhere;cursor:pointer}
.list-tag-chip b{font-variant-numeric:tabular-nums}.list-tag-chip b:empty{display:none}
.list-tag-chip [aria-hidden]{color:var(--ink-2)}
.list-tag-chip:hover{border-color:var(--ink-3)}
.list-tag-chip[aria-pressed=true]{background:var(--filter-selected-bg);border-color:var(--filter-selected-ink);
color:var(--filter-selected-ink)}
/* Item 941: a tag under the title is a small filled pill with a #, so it differs from the unit words. */
.list-row-tags .list-tag-chip{min-height:22px;padding:1px 8px;font-size:12px;
background:color-mix(in srgb,var(--accent) 12%,var(--card));border-color:transparent}
.list-row-tags .list-tag-chip [data-tag-label]::before{content:"#";color:var(--ink-2);margin-right:1px}
.list-row-tags .list-tag-chip[aria-pressed=true]{background:var(--filter-selected-bg);border-color:var(--filter-selected-ink)}
.list-tag-field{position:relative;max-width:100%}
.list-tag-field input{width:8rem;min-height:26px;border-radius:8px}
.list-tag-field input:is(:focus,:not(:placeholder-shown)){border-color:var(--accent)}
[data-tag-choices]{position:absolute;z-index:3;inset-block-start:calc(100% + 4px);inset-inline-start:0;
display:grid;justify-items:start;gap:4px;box-sizing:border-box;width:max-content;
max-width:min(18rem,70vw,var(--tag-menu-width,100vw));max-height:min(14rem,var(--tag-menu-height,100vh));
overflow:auto;padding:4px;border:1px solid var(--line);border-radius:8px;background:var(--card)}
[data-tag-choices][data-tag-above]{inset-block-start:auto;inset-block-end:calc(100% + 4px)}
[data-tag-choices][hidden]{display:none}
.list-tag-editor .list-tag-controls{margin-bottom:4px}
[data-tag-pending],[data-tag-error]{margin:4px 0 0;font-size:13px}
[data-tag-pending]{color:var(--ink-2)}[data-tag-error]{color:var(--error)}
@media(min-width:961px) and (max-height:650px){
 .list-tag-editor{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px}
 .list-tag-editor h3,.list-tag-editor .list-tag-controls{margin:0}
 .list-tag-editor :is([data-tag-pending],[data-tag-error]){flex-basis:100%}
}
[data-tag-empty]:not([aria-pressed=true]){color:var(--ink-3)}
#list-tag-notices,[data-list-card-undo]{position:fixed;z-index:3;inset:auto 16px 24px;display:grid;justify-items:center;pointer-events:none}
.list-tag-notice{display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px;padding:2px 8px;max-width:100%;
border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font-size:13px;
overflow-wrap:anywhere;pointer-events:auto}
.list-tag-notice button{border:none;background:none;color:var(--accent);font:inherit;cursor:pointer;padding:2px}
[data-title-controls]{display:contents}
[data-title-tail]{display:inline-block;max-width:100%;overflow-wrap:anywhere}
[data-title-line] [data-edit-title]{display:none}
[data-list-item]:not([data-state="Closed"]) .list-row.open [data-edit-title]{display:inline-flex;
vertical-align:middle;align-items:center;justify-content:center;min-width:24px;min-height:24px;
margin:0 0 0 4px;padding:2px;border:0;border-radius:4px;background:none;color:var(--ink-3)}
.list-row.open [data-edit-title]:hover,[data-edit-title]:focus-visible{color:var(--ink)}
[data-edit-title]:focus-visible{outline-offset:-2px}
[data-title-editor]:not([hidden]){display:flex;align-items:center;flex-wrap:wrap;gap:6px}
[data-title-editor] input{box-sizing:border-box;flex:1 1 calc(100% + var(--title-reach,0px));min-width:0;
margin-left:calc(-1 * var(--title-reach,0px));position:relative;padding:6px 8px;font:inherit;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:8px}
[data-title-editor] button{margin:0}
[data-title-error]{margin:4px 0;color:var(--error);font-size:13px}
.list-row.open:has([data-open-tag-editor]) .list-tag-cell{display:none}
[data-open-tag-editor]{margin-top:5px}
.list-value-picker{display:flex;flex-wrap:wrap;align-items:center;gap:5px;min-width:0;max-width:100%}
[data-value-pills]{display:contents}
[data-value-pill]{display:inline-flex;align-items:center;gap:4px;max-width:100%;min-height:20px;
 padding:0 4px 0 6px;border:1px solid var(--accent);border-radius:999px;background:var(--card);
 color:var(--ink);font-size:12px;line-height:18px;overflow-wrap:anywhere}
[data-value-pill] button{display:grid;place-items:center;width:15px;height:16px;min-height:0;padding:0;margin:0;
 border:0;border-radius:50%;background:none;color:var(--ink-2);font:inherit;cursor:pointer}
[data-value-pill] button:hover{background:var(--hover);color:var(--ink)}
.list-value-picker input{box-sizing:border-box;width:8ch;max-width:100%;height:22px;padding:0 3px;
 border:0;background:none;color:var(--ink);font:inherit;font-size:13px}
.list-value-picker input:focus{outline:none}
.list-value-picker input:focus::placeholder,.list-value-picker:has([data-value-pill]) input::placeholder{color:transparent}
.list-value-picker:has([data-value-pill]) input:placeholder-shown{width:1ch}
[data-value-choices]{position:fixed;inset:auto;margin:0;box-sizing:border-box;width:212px;
 max-width:calc(100vw - 16px);max-height:min(218px,var(--value-menu-height));overflow:auto;overscroll-behavior:contain;
 padding:4px;border:1px solid var(--ink-3);border-radius:8px;background:var(--card);color:var(--ink);
 box-shadow:0 3px 12px #0004;font-size:13px}
[data-value-choices] [role=option]{min-height:26px;box-sizing:border-box;padding:3px 7px;border-radius:5px;
 line-height:20px;overflow-wrap:anywhere;cursor:pointer}
[data-value-choices] [aria-selected=true]{background:var(--hover);outline:1px solid var(--ink-3);outline-offset:-1px}
[data-value-choices] mark{background:none;color:inherit;font-weight:700;text-decoration:underline}
.list-field-description h3{display:flex;align-items:center;gap:4px}
[data-edit-description]{display:inline-flex;align-items:center;justify-content:center;min-width:24px;min-height:24px;
margin:0;padding:2px;border:0;border-radius:4px;background:none;color:var(--ink-3);cursor:pointer}
[data-edit-description]:hover,[data-edit-description]:focus-visible{color:var(--ink)}
.description-box{max-height:calc(8 * 1.5em);overflow:auto;padding:8px 12px;border:1px solid var(--line);
border-radius:8px;line-height:1.5;overflow-wrap:anywhere}
.description-box>:first-child{margin-top:0}
.description-box>:last-child{margin-bottom:0}
.description-box[hidden]{display:none}
.description-empty{color:var(--ink-3)}
[data-description-editor]:not([hidden]){display:grid;gap:6px}
[data-description-editor] textarea{box-sizing:border-box;width:100%;min-height:9em;padding:8px 12px;font:inherit;
line-height:1.5;resize:vertical;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:8px}
[data-description-editor]>div{display:flex;gap:6px}
[data-description-editor] button{margin:0}
[data-description-error]{margin:4px 0;color:var(--error);font-size:13px}
@media(pointer:coarse){[data-edit-description]{min-width:44px;min-height:44px}}
.list-action-notice{min-height:44px;padding:6px 8px}
.list-action-notice button{margin:0}
"""

DONE_COLORS = console_theme.palette("--done:#166534;--done-bg:#dcfce7", "--done:#3fb950;--done-bg:rgb(63 185 80 / 0.12)",
                                    "--done:#b9f8cf;--done-bg:transparent")
STYLE = (record_table.STYLE + record_table.DATE_TIME_STYLE + '<style>' + DONE_COLORS + TAG_STYLE + review_page.QUESTION_COLOR_RULE
         + review_page.SUBMISSION_EVIDENCE_STYLE + review_page.REVIEW_FORM_STYLE + page_frame.UNDO_TOAST_STYLE) + '''
[data-list-review-dialog]{position:fixed;inset:0;margin:calc(var(--page-window-top,0px) + 16px) auto auto;
width:min(1060px,calc(100% - 48px));
max-width:none;max-height:calc(100dvh - 32px - var(--page-window-top,0px));padding:0;
border:1px solid var(--line);border-radius:12px;
background:var(--card);color:var(--ink);overflow:hidden;box-sizing:border-box}
[data-list-review-dialog][open]{display:flex;flex-direction:column}
[data-list-review-dialog]::backdrop{background:#0007}
.list-review-heading{display:flex;flex:none;align-items:flex-start;justify-content:space-between;gap:12px;
padding:12px 24px;border-bottom:1px solid var(--line)}
.list-review-heading h2{min-width:0;max-height:25dvh;overflow:auto;overflow-wrap:anywhere;
margin:0;font-size:17px;line-height:32px}
.list-review-close{flex:none;margin:0;min-height:32px;padding:4px 12px;
font-size:13px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink)}
[data-list-linked-overlay]{min-height:0;overflow:auto;margin:0;border:0;border-radius:0}
[data-list-linked-overlay] [data-list-item]{margin:0}
[data-list-linked-overlay]>[role=status]{margin:0;padding:16px 24px}
[data-list-review-dialog]:has([data-list-linked-overlay]:not([hidden])) .list-review-heading h2{
position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden;white-space:nowrap}
[data-list-linked-overlay]:not([hidden]){flex:0 1 auto}
[data-list-review-dialog]:has([data-list-linked-overlay]:not([hidden])) .list-review-close{margin-inline-start:auto}
[data-list-review-dialog] iframe{display:block;width:100%;height:var(--review-card-height,15rem);
min-height:0;border:0}
:root[data-list-review-open]{overflow:hidden}
:root[data-list-review-fullscreen]{scrollbar-gutter:auto}
[data-list-review-dialog][data-fullscreen]{width:100vw;height:calc(100dvh - var(--page-window-top,0px));border:0;
max-height:none;border-radius:0;margin:var(--page-window-top,0px) 0 0}
[data-list-review-dialog][data-fullscreen] iframe{flex:1;height:0}
[data-record-filters] .record-filter-row button{max-width:100%;overflow-wrap:anywhere}
.list-show-controls{display:flex;align-items:center;flex-wrap:wrap;gap:4px 12px;margin-bottom:8px}
.list-show-controls .record-filter-row{min-width:0;margin-bottom:0}
.list-show-filter [data-hidden-action-status]{margin:0 0 8px calc(5rem + 8px)}
@media(max-width:620px){
.list-show-filter{display:flex;flex-direction:column;gap:4px;margin-bottom:8px}
.list-show-controls{display:contents}
.list-show-filter [data-hidden-action-status]{margin-bottom:0}
}
@media(max-width:620px) and (max-height:260px){
[data-record-filters] .record-filter-row{grid-template-columns:minmax(0,1fr)}
.list-show-filter [data-hidden-action-status]{margin-inline-start:0}
}
[data-list-count]{margin-bottom:8px;color:var(--ink-2);font-size:13px;text-align:right;overflow-wrap:anywhere}
[data-linked-item]{margin-top:16px}
[data-linked-item]:has([data-list-item][data-send-held]){display:none}
[data-linked-item] h2{font-size:14px;margin:0 0 8px}
[data-linked-item] th{padding:8px}
.list-table th[data-list-producer] button{color:var(--producer-label-color,inherit)}
.list-table th[data-list-producer] [data-sort-mark]{color:var(--accent)}
.list-number-column{width:6%}
@media(960px < width <= 1100px){.list-number-column{width:62px}}
.list-owner-column{width:var(--list-owner-width,4.5rem)}
.list-next-step-column{width:23%}
.list-owner-name{display:block;overflow-wrap:anywhere;hyphens:none}
.list-table td[data-label="Next step"]>:first-child{margin-top:0}.list-table td[data-label="Next step"]>:last-child{margin-bottom:0}
.list-command{contain:inline-size}
.list-command .code-block{margin:0}
.list-command pre code{display:block;white-space:pre;overflow-wrap:normal;overflow-x:auto;
scrollbar-width:thin;scrollbar-color:var(--ink-3) transparent}
.list-done{margin:0 0 16px;padding:10px 12px;border-left:4px solid var(--done);border-radius:6px;
background:var(--done-bg);line-height:1.45}
.list-done p{display:grid;grid-template-columns:64px 1fr;margin:0}
.list-needs-me{margin:0 0 16px;padding:10px 12px;border-left:4px solid light-dark(#835600,#edc46d);border-radius:6px;
background:light-dark(#fdf3dc,rgb(237 196 109/.1));line-height:1.45}
.list-needs-me p{margin:0}
.list-needs-me strong{color:light-dark(#835600,#edc46d)}
.list-done p span:first-child{color:var(--ink-3)}
.list-done .list-done-mark{display:block;margin-bottom:6px}
.list-done-mark span{display:inline-block;padding:1px 8px;border-radius:4px;background:var(--done);color:var(--card);
font-weight:700}
.list-item-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));column-gap:16px}
.list-item-fields section{grid-column:span 2}
.list-item-fields .list-field-eta{grid-column:auto}
@media(min-width:961px) and (max-height:650px){
 .list-item-fields :is(.list-field-next_step,.list-field-done_when){grid-column:auto}
 .list-item-fields h3{margin-top:8px}
}
.list-table .item-url{color:var(--accent);overflow-wrap:anywhere}
.item-links ul{list-style:none;padding:0;margin:0 0 16px}
.item-links li{padding:6px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
.item-links li:first-child{padding-top:0;border-top:0}
.list-panel.list-panel-column{display:block}
.list-lead-cards:empty{display:none}
.list-panel .list-lead-cards>section{margin:12px 0 14px;padding:12px 14px;border:1px solid var(--line);border-left:3px solid var(--accent);
 border-radius:10px;background:var(--card)}
.list-panel .list-lead-cards>section h3:first-child{margin-top:0}
.list-lead-cards .list-field-latest_status p{font-size:15px;line-height:1.5;color:var(--ink)}
.list-panel .list-lead-cards>.page-question[data-studio-question-card]{padding-block:12px;border-bottom:1px solid var(--line)}
.list-log-toggle{display:inline-flex;align-items:center;gap:8px;margin-top:16px;padding:5px 12px;border:1px solid var(--line);
 border-radius:999px;background:transparent;color:var(--ink);font:inherit;font-size:13px;cursor:pointer}
.list-log-toggle b{color:var(--ink-2);font-weight:600}
.list-log-toggle .list-chevron{color:var(--ink-3)}
.list-log-toggle[aria-expanded="true"] .list-chevron{transform:rotate(90deg)}
.list-log-fold{margin-top:10px;padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.list-log-fold>.list-log-panel{contain:none}.list-log-fold>.list-log-panel>h3{display:none}
.list-log-fold .list-log-scroll{max-height:var(--list-log-max-height)}
.item-links .link-table,.list-changes .link-table{display:grid;grid-template-columns:minmax(0,1fr) 62px 116px 104px 64px;
column-gap:12px;list-style:none;padding:0;margin:0 0 16px;font-size:14px}
.link-table>li{display:grid;grid-column:1/-1;grid-template-columns:subgrid;align-items:center;padding:5px 0;
border-top:1px solid var(--line);overflow-wrap:anywhere}
.link-table>li[hidden]{display:none}
.item-links .link-table>li.link-head,.list-changes .link-table>li.link-head{padding-top:0;border-top:0;font-size:11px;
font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--ink-3)}
.link-table .not-yet{color:var(--ink-3)}
.link-table .list-state{font-size:11px;padding:1px 7px}
.link-table>li>:last-child{justify-self:end}
[data-unlink-item]{display:inline-grid;place-items:center;width:26px;height:26px;margin:0;padding:0;border:0;
background:none;color:var(--ink-3);cursor:pointer}
[data-unlink-item] svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
[data-unlink-item]:hover{color:#e5675c}
.link-table>li.link-undo{display:block;grid-column:1/-1;padding:6px 0;color:var(--ink-2)}
.link-undo .list-tag-notice{padding:0;min-height:0;border:0;background:none;box-shadow:none}
[data-unlink-error]{color:var(--error);font-size:13px}
.link-add{display:flex;align-items:center;gap:8px;margin:0 0 16px}
.link-add-field{position:relative;flex:1;min-width:0}
.link-add input{box-sizing:border-box;width:100%;min-height:30px;padding:4px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--ink);font:inherit;font-size:13px}
.link-add select{min-height:30px}
[data-link-add-submit]{min-height:30px;padding:0 14px;border:1px solid var(--line);border-radius:6px;background:var(--card);
color:var(--ink);font:inherit;font-size:13px;font-weight:600;cursor:pointer}
[data-link-add-submit]:disabled{cursor:default;opacity:.6}
.link-add-matches{position:absolute;z-index:4;left:0;right:0;top:calc(100% + 4px);max-height:280px;overflow:auto;margin:0;
padding:4px 0;list-style:none;border:1px solid var(--line);border-radius:8px;background:var(--card);
box-shadow:0 8px 24px rgb(0 0 0 / .35);font-size:13px}
.link-add-matches li{padding:7px 12px;cursor:pointer;overflow-wrap:anywhere}
.link-add-matches li:hover,.link-add-matches li[aria-selected="true"]{background:var(--hover)}
.link-add-matches b{margin-right:6px;color:var(--accent)}
.item-links[data-linked-items] .link-table{grid-template-columns:minmax(0,1fr) 62px 116px 104px 92px 26px}
.link-table .link-state,.sequence-state{display:flex;flex-direction:column;align-items:flex-start;gap:2px}
[data-list-waits],[data-start-delay-note]{display:block;font-size:12px;color:var(--ink-3)}
.link-order{min-height:26px;margin:0;padding:0 6px;border:1px solid var(--line);border-radius:5px;
background:var(--card);color:var(--ink);font:inherit;font-size:12px;cursor:pointer}
.link-order.after{border-color:var(--accent);color:var(--accent);font-weight:600}
.link-order:disabled{cursor:default;opacity:.6}
.item-sequence{margin-block:16px}
.item-sequence h3>span{font-weight:400}
.sequence-note{margin:0 0 8px;color:var(--ink-3);font-size:13px}
.sequence-line{display:flex;align-items:stretch;list-style:none;padding:0;margin:0}
.sequence-step{position:relative;display:flex;flex-direction:column;gap:6px;flex:1 1 0;min-width:0}
.sequence-step+.sequence-step{margin-left:18px}
.sequence-step+.sequence-step::before{content:'›';position:absolute;left:-13px;top:50%;transform:translateY(-50%);
color:var(--ink-3);font-size:18px}
.sequence-step.parallel{flex-grow:1.25;padding-left:8px;border-left:2px solid var(--accent)}
.sequence-step.parallel+.sequence-step::before,.sequence-step+.sequence-step.parallel::before{left:-14px}
.sequence-parallel{font-size:10px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--ink-3)}
.sequence-step>ol{display:flex;flex-direction:column;gap:6px;flex:1;list-style:none;padding:0;margin:0}
.sequence-item{display:flex;flex-direction:column;gap:3px;flex:1;min-width:0;padding:6px 9px;border:1px solid var(--line);
border-radius:6px;font-size:13px}
.sequence-step.parallel .sequence-item{flex:none}
.sequence-item.done{opacity:.45}
.sequence-item.here{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.sequence-top{display:flex;align-items:center;gap:6px}
.sequence-top a{color:var(--accent);font-weight:600}
.sequence-here{margin-left:auto;font-size:10px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;
color:var(--accent)}
.sequence-title{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.sequence-item .list-state{font-size:10.5px;padding:0 6px}
@media(max-width:640px){.sequence-line{flex-direction:column}
 .sequence-step+.sequence-step{margin:18px 0 0}
 .sequence-step+.sequence-step::before,.sequence-step.parallel+.sequence-step::before,
 .sequence-step+.sequence-step.parallel::before{left:50%;top:-16px;transform:translateX(-50%) rotate(90deg)}
 .item-links[data-linked-items] .link-table{grid-template-columns:minmax(0,1fr) auto auto auto}}
.list-changes{margin-block:16px}
.list-changes>ul>li>details{margin:0;min-width:0}
.list-changes summary{display:flex;align-items:baseline;gap:6px;min-height:28px;padding:2px 0;
 box-sizing:border-box;cursor:pointer;font-weight:600;list-style:none;overflow-wrap:anywhere}
.list-changes .change-id{color:var(--accent)}
.list-changes .change-closed{color:var(--ink-3)}
.list-changes summary::-webkit-details-marker{display:none}
.list-changes details[open]>summary .list-chevron{transform:rotate(90deg)}
.list-changes summary [data-new-answer]{white-space:nowrap;font-weight:400;margin-inline-start:auto}
.list-changes summary [data-new-answer]::before{content:'';display:inline-block;width:8px;height:8px;
 border-radius:50%;background:currentColor;margin-inline-end:5px}
.list-changes .link-table>li>:is([data-change-card],.change-verdicts,.change-notice,.change-result){grid-column:1/-1;justify-self:stretch}
.list-changes .link-table>li:has(>details:not([open]))>[data-change-card],
.list-changes .link-table>li[data-change-done]:has(>details:not([open]))>.change-verdicts{display:none}
.change-verdict{display:inline-flex;align-items:center;font-size:13px;color:var(--ink-2)}
.change-verdict.works{color:light-dark(#067847,#34bd91)}
.change-verdict.not-works{color:light-dark(#b5222b,#ff747b)}
.change-verdict.change-check-pending{color:var(--accent)}
.change-verdicts:not([hidden]){display:flex;flex-wrap:wrap;gap:6px;padding:2px 0 4px}
.change-verdicts button{margin:0;padding:3px 9px;min-height:26px;border:1px solid var(--line);border-radius:5px;
background:var(--card);color:var(--ink);font:inherit;font-size:12px;cursor:pointer}
.change-verdicts button:first-child{border-color:var(--accent);color:var(--accent)}
.change-verdicts button:hover:enabled{border-color:var(--ink-3)}
.change-verdicts button:disabled{cursor:default;opacity:.5}
.change-verdicts [aria-pressed=true][data-change-verdict=works]{color:light-dark(#067847,#34bd91)}
.change-verdicts [aria-pressed=true][data-change-verdict="not works"]{color:light-dark(#b5222b,#ff747b)}
@media(pointer:coarse){[data-unlink-item],.link-order,.change-verdicts button{min-height:44px}}
@media(max-width:640px){.item-links .link-table,.list-changes .link-table{grid-template-columns:minmax(0,1fr) auto auto}
 .link-table>li>:is(.link-main,.link-eta),.link-table>li.link-head>:is(:nth-child(2),:nth-child(3)){display:none}}
.studio-change-card{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:16px;min-width:0}
.studio-change-card .review-box-meta{display:flex;flex-wrap:wrap;align-items:center;gap:10px;color:var(--ink-3);font-size:13px}
.studio-change-card .change-open{color:var(--warning);border-color:currentColor}
.studio-change-card .change-image img{display:block;width:min(100%,280px);height:auto;border-radius:6px}
.studio-change-card>.list-log-panel{contain:none;margin-block:14px 8px;min-height:0}
.studio-change-card :is(.review-source,[data-change-exchange] time){color:var(--ink-3);font-size:13px}
.studio-change-card [data-change-exchange]{border-block:1px solid var(--line);padding-block:4px 8px;margin-block:12px}
.studio-change-card [data-review-form]{margin-top:12px}
.studio-change-card .review-actions{display:grid;gap:8px}
.studio-change-card .review-action-group>span{display:block;color:var(--ink-3);font-size:11px;text-transform:uppercase}
.studio-change-card .review-action-group{border:0;padding:0}
.studio-change-card .review-action-group>div{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px}
.studio-change-card .review-actions button{font-size:14px;min-height:34px;padding:4px 10px}
.change-notice{display:block;font-size:13px;color:var(--ink-2)}
.item-links .item-link-label{color:var(--accent);font-weight:600;text-decoration:none}
.item-links .item-link-label:is(:hover,:focus-visible){text-decoration:underline}
a:is(.list-top-link,[data-list-linked-card]){color:var(--accent);overflow-wrap:anywhere;text-decoration:underline}
.item-link-field{color:var(--ink-2);margin-inline-start:8px}
.item-link-address{display:block;color:var(--ink-3);font-size:12px;margin-top:2px}
.list-actions{position:relative}
:is(.list-tell,.list-actions,.list-parking-actions,[data-title-editor])>button,.list-park [data-later-toggle]{
 border:1px solid var(--ink-3);border-radius:8px;background:var(--card);color:var(--ink);cursor:pointer
}
[data-list-item][data-parked]:not([data-parked="false"])
 [data-feedback-form]:has([value="read"]):has(:is([value="top"],[value="clear-top"]))
 :is(.list-actions:not(.list-repair-actions)>button,.list-parking-actions>button,.list-park [data-later-toggle]){
 padding-inline:6px
}
[data-list-item][data-parked]:not([data-parked="false"])
 [data-feedback-form]:has([value="read"]):has(:is([value="top"],[value="clear-top"]))
 .list-actions:not(.list-repair-actions){column-gap:6px}
.list-tell>[data-send-status]:empty{display:none}
[data-feedback-form] button[value="read"][aria-description]{position:relative}
[data-feedback-form] button[value="read"][aria-description]:is(:hover,:focus-visible)::after{
 content:attr(aria-description);position:absolute;z-index:3;right:0;bottom:calc(100% + 6px);
 white-space:nowrap;padding:6px 8px;background:var(--card);color:var(--ink);
 border:1px solid var(--ink-3);border-radius:6px;font-size:13px;font-weight:normal;pointer-events:none
}
.list-ask{border:1px solid var(--warning);border-radius:8px;padding:12px 14px;margin:0 0 12px}
.list-ask h3{color:var(--warning);margin:0 0 8px}
.list-ask dl{display:grid;grid-template-columns:7.5rem minmax(0,1fr);gap:4px 12px;margin:0 0 10px}
.list-ask dt{color:var(--ink-3)}.list-ask dd{margin:0;overflow-wrap:anywhere}
.list-ask form{display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px}
.list-ask button{min-height:32px;padding:6px 18px;border:0;border-radius:6px;background:var(--warning);color:#1b1b1b;
font-weight:600;cursor:pointer}
.list-ask button:disabled{opacity:.45;cursor:default}
.list-ask small{color:var(--ink-3)}
.list-go-sent{margin:0 0 12px;padding:10px 14px;border-left:3px solid var(--done);border-radius:4px;background:var(--done-bg);
overflow-wrap:anywhere}
.list-go-sent b{color:var(--done)}
.list-parking-actions{display:flex;gap:inherit;margin-inline-start:auto}
.list-table [data-parked]:not([data-parked="false"]) [data-list-check]{display:none}
.list-table .list-row.open :is([data-parked-note],[data-scheduled-note],[data-start-delay-note]){display:none}
[data-list-item]:has(>.list-row [data-preview-parking]) :is([data-parked-note],[data-scheduled-note],[data-parked-detail],[data-list-check]){display:none}
.list-row:has([data-preview-read]) [data-new-answer]{display:none}
.list-row:has([data-studio-action-preview]) .list-state:not([data-studio-action-preview]){display:none}
.list-state.scheduled{color:light-dark(#12666d,#62d7dd);background:light-dark(#e7f7f8,#103238)}
.list-type{display:inline-flex;vertical-align:-3px;margin-inline-end:6px}.list-type svg{width:16px;height:16px}
.list-type-chip{display:inline-flex;vertical-align:-3px;margin-inline-end:5px}.list-type-chip svg{width:15px;height:15px}
[data-filter-row] button[aria-pressed=true] .list-type-chip{color:currentColor!important}
.list-state.state-new{color:light-dark(#4f4f4f,#d2d2d2);background:light-dark(#f0f0f0,rgb(255 255 255/.06))}
.list-state.state-working{color:light-dark(#1f5fae,#5aa8ff);background:light-dark(#e8f1fd,rgb(90 168 255/.13))}
.list-state.state-needs-me{color:light-dark(#835600,#edc46d);background:light-dark(#fdf3dc,rgb(237 196 109/.15))}
.list-state-note{display:block;font-weight:600}
.list-state-note[hidden]{display:none}
.list-state-note.state-blocked{color:light-dark(#b42323,#ff7070)}
.list-state-note.state-needs-me{color:light-dark(#835600,#edc46d)}
.list-state.state-blocked{color:light-dark(#b42323,#ff7070);background:light-dark(#fde8e8,rgb(255 112 112/.13))}
.list-state.state-paused{color:light-dark(#5b3fb0,#b49cff);background:light-dark(#efeafd,rgb(180 156 255/.13))}
.list-state.state-answered{color:light-dark(#6a45c2,#af90ed);background:light-dark(#f1ecfd,rgb(175 144 237/.15))}
.list-state.state-delivered{color:light-dark(#1d7a3c,#6fd08c);background:light-dark(#e5f6ea,rgb(111 208 140/.13))}
.list-state.state-closed{color:light-dark(#767676,#8c8c8c);background:transparent}
.list-park [data-later-menu]{max-height:calc(100dvh - 32px);overflow:auto;
 transform:translate(var(--list-picker-x,0px),var(--list-picker-y,0px))}
.list-park [data-later-menu] [data-later-preset]{display:block;width:calc(100% - 12px);margin:6px 6px 4px}
.list-park [data-later-custom]:not([hidden]){display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:6px 12px;align-items:start}
.list-park[data-park-only] [data-later-custom]:not([hidden]){grid-template-columns:minmax(0,1fr)}
.list-park .later-save{grid-column:1 / -1}
.list-schedule-fields{display:grid;gap:6px;min-width:0}
.list-schedule-fields small{color:var(--ink-2);contain:inline-size;overflow-wrap:anywhere}
.list-schedule-fields textarea{width:100%;box-sizing:border-box;margin:0;resize:vertical}
:is(.list-schedule-fields,.list-schedule-dialog) :is(select,input:not([type=radio])){
 font:inherit;padding:5px 7px;min-width:0;max-width:100%;border:1px solid var(--line);
 border-radius:8px;background:var(--bg);color:var(--ink)
}
.list-schedule-dialog{width:min(26rem,calc(100vw - 32px));max-height:calc(100dvh - 32px);
 box-sizing:border-box;overflow:auto;padding:16px;border:1px solid var(--line);
 border-radius:12px;color:var(--ink);background:var(--card);box-shadow:0 10px 32px #0006}
.list-schedule-dialog::backdrop{background:#0005}
@media(min-width:1100px){
 .list-schedule-dialog[data-beside-picker]{margin:0;inset:auto;left:var(--schedule-left);top:var(--schedule-top)}
}
.list-table [data-state="Scheduled"] .list-eta-text{white-space:normal;overflow:visible}
.list-schedule-dialog [hidden]{display:none!important}
.list-schedule-dialog h3{margin:0 0 12px;font-size:1rem}
.list-schedule-dialog fieldset{display:grid;gap:8px;margin:12px 0;padding:0;border:0}
.list-schedule-dialog [data-scope-this]:has(input:disabled){opacity:.6}
.list-schedule-dialog legend{padding:0 0 6px;color:var(--ink-2)}
.list-repeat-line,.list-repeat-buttons{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.list-repeat-buttons{justify-content:flex-end;margin-top:12px}
.list-schedule-dialog button{font:inherit;border:1px solid var(--line);border-radius:8px;min-height:34px;
 padding:4px 10px;background:var(--bg);color:var(--ink);cursor:pointer}
.list-schedule-dialog :is(.primary,[aria-pressed=true]){background:var(--accent);color:#fff}
.list-schedule-dialog [type=number]{width:4rem}
.list-schedule-dialog [data-weekday]{border-radius:50%;min-width:34px}
:is([data-schedule-status],[data-dialog-status],[data-repeat-start-status]):empty{display:none}
@media(max-width:1100px){
 .list-park [data-later-custom]:not([hidden]){grid-template-columns:minmax(0,1fr)}
}
@media(max-width:620px){
 .list-park [data-later-menu]{position:fixed;inset:16px auto auto 16px;max-width:calc(100% - 32px);transform:none}
 .list-parking-actions{flex-wrap:wrap;justify-content:flex-end}
}
.list-table[data-park-overflow],.list-table tbody[data-park-overflow]{overflow:visible}
.list-tell{display:flex;justify-content:flex-end;align-items:center;gap:10px;flex-wrap:wrap}
.work-item-menu{position:relative}
.work-item-menu>[role=menu]{position:absolute;right:0;bottom:calc(100% + 6px);z-index:10;min-width:330px;padding:6px;border:1px solid var(--line);border-radius:8px;background:var(--card);box-shadow:0 6px 20px #0006}
.work-item-menu>[role=menu] p{margin:4px 8px 6px;color:var(--ink-2);font-size:13px}
.work-item-menu [role=menuitem]{display:grid;grid-template-columns:110px 1fr;gap:8px;width:100%;padding:7px 8px;border:0;border-radius:5px;background:transparent;color:inherit;font:inherit;text-align:left;cursor:pointer}
.work-item-menu [role=menuitem]:is(:hover,:focus-visible){background:color-mix(in srgb,var(--ink) 8%,transparent)}
.work-item-menu [role=menuitem] b{font-weight:600}
.work-item-menu [role=menuitem] span{color:var(--ink-2)}
.list-tell button:disabled{opacity:.45;cursor:default}.list-tell [data-send-status]{margin-left:0}
[data-action-words-retries]{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:8px}
[data-words-retry]{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap}
[data-words-retry]>div{flex:1 1 12rem;min-width:0;overflow-wrap:anywhere}
[data-words-retry-text]{white-space:pre-wrap}
[data-words-retry]>button{min-height:32px}
[data-question-read] textarea{margin-bottom:20px}
[data-studio-question-update]{
 --nav:light-dark(#f8f9fc,#141b28);--text:light-dark(#192339,#e4eaf4);
 --border:light-dark(#e1e5ed,#2d3748);--accent:light-dark(#2849a3,#c2d4ff);--active:light-dark(#e8edfd,#253758);
 box-sizing:border-box;height:44px;margin-inline-end:auto;white-space:nowrap
}
[data-studio-question-update] button{min-height:0;margin:0;background:var(--active)}
.list-log dl{display:grid;grid-template-columns:min(7rem,42%) minmax(0,1fr);gap:2px 12px;margin:4px 0 0}
.list-log dt{color:var(--ink-3)}.list-log dd{margin:0;overflow-wrap:anywhere}
.list-log dd>:last-child{margin-bottom:0}
.list-log dl li{display:list-item;padding:0;border:0}
.list-log>li.question{border-inline-start:3px solid var(--type-color);padding-inline-start:6px}
.list-log .log-evidence{margin:0}
.list-log .log-evidence summary{min-height:24px}
.list-log .log-evidence div{white-space:pre-wrap}
.page-question p{white-space:pre-wrap;overflow-wrap:anywhere}
.page-question time{color:var(--ink-3);font-size:13px}
.page-question[data-studio-question-card]{padding-block:8px 16px;border-bottom:1px solid var(--line)}
[data-studio-question-card] [data-review-form]{margin-top:12px}
[data-studio-question-card] .review-actions{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
[data-studio-question-card] .review-actions>.later-menu{margin-inline-start:auto}
[data-studio-question-card] [data-review-body] h2{font-size:14px;margin:12px 0 4px}
[data-studio-question-card] .question-choices{display:grid;gap:4px;border:0;margin:12px 0;padding:0}
[data-studio-question-card] .question-choices label{display:flex;gap:8px;align-items:baseline}
.list-table small[data-new-answer]{color:var(--accent)}
.page-question .question-unread{margin-inline-start:6px;color:var(--accent);text-transform:none}
.list-panel:has([data-waiting-note]:not([hidden])){min-height:12rem}
.list-panel [data-waiting-note]{margin-top:16px}
.list-panel [data-closed-note]{margin-top:16px;color:var(--ink-2)}
.list-table td[data-label="State"]{color:var(--ink)}
.list-table td[data-label="Producer"],.list-table td[data-label="ETA"]{color:var(--ink-2)}
.list-eta{display:block;position:relative;min-width:0}
.list-eta-text{display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.list-eta:focus-visible{outline:2px solid currentColor;outline-offset:2px}
.list-eta-full{display:none;position:absolute;inset-block-start:calc(100% + 4px);inset-inline-end:0;z-index:5;
width:max-content;max-width:min(28rem,calc(100vw - 4rem));padding:6px 8px;background:var(--card);
border:1px solid var(--line);border-radius:6px;overflow-wrap:anywhere}
.list-eta:focus-visible .list-eta-full{display:block}
/* List 1088: the approved Studio design of the List rows and the open item. */
.list-producer-column{width:80px}.list-state-column{width:14%}.list-eta-column{width:82px}.list-tags-column{width:100px}
@media(min-width:961px){
.list-number-column{width:70px}
.list-state-column{width:var(--list-state-width,14%)}.list-next-step-column{width:var(--list-next-width,21%)}
.list-table th,.list-table th button{font-size:13px;font-weight:600;color:var(--ink-2);text-transform:none;letter-spacing:0}
.list-table thead th:not(:has(button)){padding:0 8px;vertical-align:middle}
.list-table .list-row>td{padding:13px 8px 14px}
.list-table .list-row>td:first-child{padding-left:20px}
.list-table .list-row>td:last-child,.list-table thead th:last-child{padding-right:20px}
.list-table td[data-label="Tags"]{text-align:left}
.list-table td[data-label="Item"] strong{font-size:15px;font-weight:600;line-height:22px;text-wrap:balance}
.list-table td[data-label="State"] [data-new-answer]:not([data-item-mark]){
 display:block;margin-top:6px;font-weight:600;color:var(--working,#5aa8ff)}
.list-table tbody[data-list-item]:has(>.list-row.open){background:var(--hover)}
.list-table tbody[data-list-item]:has(>.list-row.open)>tr>td{border-bottom:0}
.list-table .list-row.open>td:first-child{box-shadow:inset 3px 0 0 var(--accent)}
.list-table tbody[data-list-item]:has(>.list-row.open)>[data-detail]>td{padding:4px 20px 0;border-bottom:1px solid var(--line);
 box-shadow:inset 3px 0 0 var(--accent)}
.list-table [data-detail] .list-panel.list-panel-column{padding:0;border-left:0}
}
.list-eta-text b{display:block;font-weight:400}
.list-eta-text small{display:block;margin-top:0;font-size:12px;line-height:17px;color:var(--ink-3)}
.list-eta.warning .list-eta-text small{color:var(--warning)}
.list-tag-cell{display:flex;flex-direction:column;align-items:flex-start;gap:6px;min-width:0}
.list-tag-cell .list-row-tags{display:flex;flex-direction:column;align-items:flex-start;gap:6px;margin:0}
.list-tag-cell .list-row-tags:empty{display:none}
.list-row-tag{display:inline-flex;align-items:center;max-width:100%}
.list-tag-cell .list-tag-chip{min-height:22px;height:auto;padding:1px 9px;border:0;border-radius:999px;font-size:12px;
 line-height:20px;color:var(--ink);background:color-mix(in srgb,var(--accent) 20%,var(--card))}
.list-tag-cell .list-tag-chip[aria-pressed=true]{background:var(--filter-selected-bg);color:var(--filter-selected-ink)}
.list-row-tag-remove{display:none;margin:0 0 0 2px;padding:0 4px;min-height:22px;border:0;border-radius:6px;
 background:none;color:var(--ink-3);font:inherit;font-size:13px;line-height:1;cursor:pointer}
.list-row-tag-remove:hover{color:var(--ink)}
.list-row:is(:hover,:focus-within) .list-row-tag-remove{display:inline-block}
.list-tag-cell .list-tag-field{width:100%}
.list-tag-cell .list-tag-field input{width:100%;min-height:22px;height:22px;padding:0 9px;border:1px dashed #55534d;
 border-radius:999px;background:transparent;font-size:12px;line-height:20px}
.list-tag-cell .list-tag-field input::placeholder{color:var(--ink-3);opacity:1}
.list-tag-cell .list-tag-field input:focus{border-style:solid;border-color:var(--accent);outline:0}
.list-tag-cell [data-tag-choices]{min-width:10rem}
.list-tag-cell :is([data-tag-pending],[data-tag-error]){margin:0;font-size:12px}
.list-panel .list-lead-cards>section{border:1px solid var(--line);border-radius:10px;background:var(--card)}
.list-panel .list-lead-cards>.list-field-latest_status{padding:13px 16px 15px;border-color:color-mix(in srgb,var(--accent) 38%,var(--line));
 background:color-mix(in srgb,var(--accent) 9%,var(--card))}
.list-panel .list-lead-cards>.list-field-latest_status h3{margin:0 0 5px;font-size:13px;line-height:19px;color:var(--working,#5aa8ff)}
.list-panel-column h3{font-size:13px;font-weight:600;letter-spacing:0;text-transform:none;color:var(--ink-2);margin:16px 0 3px}
.list-panel-column :is(p,li){text-wrap:pretty}
.list-panel-column .description-box{padding:0;border:0;border-radius:0}
.list-tag-cell .list-tag-chip [data-tag-label]::before{content:none}
.item-links .link-table>li.link-head,.list-changes .link-table>li.link-head{font-size:12px;font-weight:400;letter-spacing:0;
 text-transform:none;color:var(--ink-3);padding:2px 0 7px}
.item-links[data-linked-items] .link-table{grid-template-columns:minmax(0,1fr) 88px 78px 94px 50px;column-gap:10px;
 font-size:14px;line-height:20px}
.item-links[data-linked-items] .link-table>li:not(.link-head,.link-undo,.link-add){min-height:44px;padding:0}
.link-table .link-item{display:flex;gap:10px;min-width:0}
.link-table .link-item>a{flex:none;min-width:34px;font-weight:600;text-decoration:none;font-variant-numeric:tabular-nums}
.link-table .link-item>span{min-width:0}
.link-table>li[data-linked-closed] .link-item>span{color:var(--ink-2)}
.link-table .link-state .link-main{padding-left:8px;font-size:11px;line-height:14px;color:var(--done)}
.link-table .link-eta{font-size:13px;line-height:17px;color:var(--ink-2);white-space:nowrap}
.link-table .link-order{width:100%;min-height:28px;border-radius:7px;font-size:13px}
.link-table>li.link-add{display:grid;padding:10px 0 0;border-top:1px solid var(--line);margin:0}
.link-table>li.link-wait{display:flex;flex-wrap:wrap;align-items:center;gap:9px;min-height:46px;color:var(--ink-2)}
.link-wait>svg{flex:none;width:15px;height:15px;fill:none;stroke:var(--ink-3);stroke-width:2;stroke-linecap:round;
 stroke-linejoin:round}
.link-table>li.link-wait .link-order{width:146px}
.start-delay-custom{display:inline-flex;align-items:center;gap:8px}
.start-delay-custom[hidden]{display:none}
.start-delay-custom input{box-sizing:border-box;width:64px;min-height:28px;padding:0 8px;border:1px solid var(--line);
 border-radius:7px;background:var(--card);color:var(--ink);font:inherit;font-size:13px}
.link-table>li.link-wait .start-delay-custom .link-order{width:auto}
.link-table>li.link-add .link-add-field{grid-column:1/4}
/* A phone hides the ETA column: the head keeps State over its column, and the Link row is one line of its own. */
@media(max-width:640px){.item-links[data-linked-items] .link-table{grid-template-columns:minmax(0,1fr) auto auto auto}
 .item-links .link-table>li.link-head>:nth-child(2){display:block}
 .link-table>li.link-add{display:flex;align-items:center;gap:8px}.link-table>li.link-add .link-order{width:auto}}
.link-table>li.link-add :is(input,select,[data-link-add-submit]){height:32px;min-height:32px;border-radius:8px;font-size:14px}
.link-table>li.link-add [data-link-add-submit]{display:inline-flex;align-items:center;justify-content:center;justify-self:end;
 margin:0;padding:0 10px;border:1px solid #55534d;background:var(--hover);color:var(--ink);line-height:1;font-weight:500}
.list-composer{border:1px solid #4a4944;border-radius:10px;background:var(--card);overflow:visible}
[data-feedback-form] .list-composer textarea{display:block;width:100%;min-height:92px;margin:0;padding:12px 14px;border:0;
 border-radius:10px 10px 0 0;background:transparent;font-size:15px;line-height:23px;outline:0}
.list-composer-bar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:8px;border-top:1px solid var(--line);
 border-radius:0 0 10px 10px;background:light-dark(#f4f3f0,#1f1f1d)}
.list-composer-bar .list-actions{margin:0;gap:8px}
.list-composer-bar .list-parking-actions{align-items:center;margin:0;padding-left:14px;border-left:1px solid var(--line)}
.list-composer-bar .list-parking-actions:not(:has(>:not([hidden]))){display:none}
.list-composer-bar [data-parked-detail]{margin:0 2px 0 0;font-size:13px;color:var(--ink-2);white-space:nowrap}
.list-composer-bar .list-tell{margin-left:auto;gap:8px}
[data-feedback-form] .list-composer-bar :is(button,[data-later-toggle]){min-height:32px;padding:0 12px;border-radius:8px;
 font-size:14px;font-weight:500}
[data-feedback-form] .list-composer-bar :is(.list-actions,.list-parking-actions)>button,
[data-feedback-form]:where(:not([data-closed-actions])) .list-repair-actions>button,
[data-waiting-actions]:where(:not([data-closed-actions])) :is(.list-actions,.list-parking-actions)>button,
[data-feedback-form] .list-park [data-later-toggle],
[data-feedback-form] .list-tell>button[value="read"]{
 border-color:var(--ink-3);background:color-mix(in srgb,var(--ink) 14%,transparent);color:var(--ink);font-weight:600}
.list-tell [value="tell"],[data-feedback-form] :is(.list-actions,.list-tell)>button[data-suggested]{
 border-color:var(--filled-accent);background:var(--filled-accent);color:var(--filled-accent-ink)}
.list-composer-bar .list-tell [value="question"]{border:1px solid #55534d;background:var(--hover);color:var(--ink)}
.list-composer-bar .list-tell [value="tell"]{font-weight:600}
.list-panel-column [data-feedback-form]{margin-top:18px;padding-top:0;border-top:0}
.list-panel .list-lead-cards>section>:last-child{margin-bottom:0}
.list-state{display:inline-flex;align-items:center;height:22px;padding:0 9px;border:0;line-height:1;white-space:nowrap}
.list-state + [data-item-mark]{margin-inline-start:4px}
.list-table td[data-label="State"] [data-item-mark]{display:flex;width:fit-content;margin:6px 0 0}
.link-table .list-state{height:20px;padding:0 8px;font-size:11.5px}
.list-state.room{color:light-dark(#11795a,#34bd91);background:light-dark(#e3f6ef,rgb(52 189 145/.16))}
.list-state:is(.state-closed,.muted){background:light-dark(#f0f0f0,rgb(255 255 255/.07))}
.list-panel-column>div>.list-log-toggle{display:flex;box-sizing:border-box;width:calc(100% + 40px);max-width:none;height:44px;margin:20px -20px 0;padding:0 20px;
 border:0;border-top:1px solid var(--line);border-radius:0;font-size:13px;font-weight:600;color:var(--ink-2)}
.list-panel-column>div>.list-log-toggle b{font-weight:400;color:var(--ink-3)}
.list-panel-column>div>.list-log-fold{margin:0 0 16px}
@media(max-width:960px){
.list-table .list-row .record-id{width:auto}
.list-table .list-row td[data-label="Producer"]{font-size:inherit}.list-table .list-row td[data-label="Item"]{font-size:17px}
.list-table .list-row td[data-label="State"]::before{content:none}
.list-table [data-keeper-produces=true] .list-row td[data-label="Producer"]{display:none}
.list-table .list-row td[data-label="ETA"]{display:flex;gap:4px}
.list-eta-text{white-space:normal;overflow:visible}
.list-table .list-row td[data-label="Producer"]::before,.list-table .list-row td[data-label="ETA"]::before{
content:attr(data-label) ': ';color:var(--ink-3)}
.list-table .list-row td[data-label="Producer"]::before{color:var(--producer-label-color,var(--ink-3))}
}
</style>'''

TAG_SCRIPT = r"""
const tagChipTemplate=document.querySelector('#list-tag-chips').content;
const rowTagTemplate=document.querySelector('#list-row-tag').content;
const undoNotices=document.querySelector('#list-tag-notices');
const tagDrafts=new Map(),tagErrors=new Map(),tagSaves=new Map(),undoItems=new Map();
let tagCatalog=new Set(),tagCounts=new Map(),selectedTags=[],tagAllCount=0,selectedTagCount=0;
let savedTagFilter='',savedTagSelection=[];
const tagControlOrSurrogate=/[\p{Cc}\p{Cs}]/u;
function listTagSelection(value){
 if(value===savedTagFilter) return savedTagSelection;
 savedTagFilter=value;
 try{
  const tags=JSON.parse(value || '[]');
  savedTagSelection=Array.isArray(tags) ? tags.filter(tag=>typeof tag==='string' && !tagControlOrSurrogate.test(tag)) : [];
 }catch{savedTagSelection=[];}
 return savedTagSelection;
}
function listTags(item){return item?.dataset.tags ? JSON.parse(item.dataset.tags) : [];}
function listTagChip(tag,kind,count){
 const button=tagChipTemplate.querySelector('[data-tag-'+kind+']').cloneNode(true);
 button.dataset.listTag=tag;
 button.querySelector('[data-tag-label]').textContent=kind==='create' ? 'Create "'+tag+'"' : tag;
 if(kind==='remove') button.setAttribute('aria-label','Remove tag '+tag);
 if(count!==undefined) button.querySelector('b').textContent=count;
 return button;
}
function showListTagSelection(active,rows,matches){
 selectedTags=listTagSelection(active.filters.tag);
 const selection={...active,filters:{...active.filters,tag:''}};
 tagCatalog=new Set();tagCounts=new Map();
 let allCount=0,selectedCount=0;
 for(const row of rows){
  const tags=listTags(row),included=matches(row,selection);
  if(included) allCount++;
  if(included && selectedTags.every(tag=>tags.includes(tag))) selectedCount++;
  for(const tag of tags){
   tagCatalog.add(tag);
   if(included) tagCounts.set(tag,(tagCounts.get(tag) ?? 0)+1);
  }
 }
 const chips=content.querySelector('[data-tag-filter-chips]');
 const all=chips.querySelector('[data-tag-all]');
 all.setAttribute('aria-pressed',String(!selectedTags.length));
 all.querySelector('b').textContent=allCount;
 tagAllCount=allCount;selectedTagCount=selectedCount;
 const choices=new Set([...tagCatalog,...selectedTags]);
 for(const chip of chips.querySelectorAll('[data-tag-filter]')){
  if(!choices.has(chip.dataset.listTag)) chip.remove();
 }
 const existing=new Map([...chips.querySelectorAll('[data-tag-filter]')].map(chip=>[chip.dataset.listTag,chip]));
 let previous=all;
 // The most used tag comes first.
 const order=[...choices].sort((one,two)=>(tagCounts.get(two) ?? 0)-(tagCounts.get(one) ?? 0) || (one<two ? -1 : one>two ? 1 : 0));
 for(const tag of order){
  const count=tagCounts.get(tag) ?? 0;
  const chip=existing.get(tag) ?? listTagChip(tag,'filter',count);
  if(previous.nextElementSibling!==chip) previous.after(chip);
  previous=chip;
  chip.querySelector('b').textContent=count;
  chip.setAttribute('aria-pressed',String(selectedTags.includes(tag)));
  chip.toggleAttribute('data-tag-empty',count===0);
 }
 for(const chip of content.querySelectorAll('[data-tag-row]')){
  const pressed=String(selectedTags.includes(chip.dataset.listTag));
  if(chip.getAttribute('aria-pressed')!==pressed) chip.setAttribute('aria-pressed',pressed);
 }
}
function setListTagSelection(tags){
 const control=content.querySelector('#list-tag > [data-tag-chip]');
 control.dataset.tagChip=tags.length ? JSON.stringify(tags) : '';
 control.click();
}
function normalizeListTag(value){return value.trim().toLowerCase().replace(/\s+/g,' ');}
function bindTagField(field,{currentTags,choose,removeLast,writeText,create=false}){
 const input=field.querySelector('[data-tag-input]'),choices=field.querySelector('[data-tag-choices]');
 const hide=()=>{choices.hidden=true;choices.replaceChildren();};
 const select=tag=>{hide();choose(tag);input.focus({preventScroll:true});};
 const suggest=()=>{
  const query=normalizeListTag(input.value);
  const chosen=currentTags();
  const matches=query ? [...tagCatalog.keys()].filter(tag=>tag.startsWith(query) && !chosen.includes(tag)).sort() : [];
  const options=matches.map(tag=>{
   const choice=listTagChip(tag,'choice',create ? undefined : (tagCounts.get(tag) ?? 0));
   choice.addEventListener('click',()=>select(tag));
   return choice;
  });
  if(create && query && query!=='none' && !query.includes(',') && !tagCatalog.has(query) &&
    !tagControlOrSurrogate.test(input.value)){
   const choice=listTagChip(query,'create');
   choice.addEventListener('click',()=>select(input.value));
   options.push(choice);
  }
  choices.replaceChildren(...options);
  choices.hidden=!options.length;
  if(options.length){
   const card=field.closest('[data-tag-editor]')?.getBoundingClientRect();
   const left=Math.max(8,card?.left ?? 0);
   const right=Math.min(document.documentElement.clientWidth-8,card?.right ?? Infinity);
   choices.style.setProperty('--tag-menu-width',Math.max(0,right-left)+'px');
   choices.style.marginInlineStart='';
   choices.style.removeProperty('--tag-menu-height');
   choices.removeAttribute('data-tag-above');
   const box=choices.getBoundingClientRect();
   const offset=Math.max(left,Math.min(box.left,right-box.width))-box.left;
   if(offset) choices.style.marginInlineStart=offset+'px';
   const panel=field.closest('.list-panel')?.getBoundingClientRect();
   if(panel && box.bottom>panel.bottom){
    const above=field.getBoundingClientRect().top-panel.top-4;
    const below=panel.bottom-box.top;
    const opensAbove=above>below;
    choices.toggleAttribute('data-tag-above',opensAbove);
    choices.style.setProperty('--tag-menu-height',Math.max(0,opensAbove ? above : below)+'px');
   }
  }
  return matches;
 };
 input.addEventListener('input',()=>{writeText(input.value);suggest();});
 field.addEventListener('focusout',event=>{if(!field.contains(event.relatedTarget)) hide();});
 field.addEventListener('keydown',event=>{
  if(event.isComposing) return;
  if(event.key==='Escape' && !choices.hidden){
   event.preventDefault();event.stopPropagation();hide();input.focus({preventScroll:true});
  }
  if(event.target!==input) return;
  if(event.key==='ArrowDown'){
   if(choices.hidden) suggest();
   const first=choices.firstElementChild;
   if(first){event.preventDefault();first.focus();}
  }
  if(event.key==='Backspace' && !input.value && !event.repeat){
   const last=currentTags().at(-1);
   if(last!==undefined){event.preventDefault();removeLast(last);}
  }
  if(event.key==='Enter'){
   event.preventDefault();
   if(create) select(input.value);
   else{
    const matches=suggest();
    const tag=matches.find(tag=>tag===normalizeListTag(input.value)) ?? matches[0];
    if(tag!==undefined) select(tag);
   }
  }
 });
}
const valuePickerTemplate=document.querySelector('#list-value-picker').content;
const valueTextWidth=document.createElement('canvas').getContext('2d');
function matchPickerValue(label,query){
 const letters=[...label],folded=letters.map(letter=>letter.toLowerCase());
 const typed=[...query].map(letter=>letter.toLowerCase());
 const start=folded.findIndex((_,index)=>typed.every((letter,offset)=>letter===folded[index+offset]));
 if(start>=0) return {rank:start===0 ? 0 : 1,marks:new Set(typed.map((_,index)=>start+index))};
 const marks=new Set();
 let index=0;
 for(const letter of typed){
  index=folded.indexOf(letter,index);
  if(index<0) return null;
  marks.add(index++);
 }
 return {rank:2,marks};
}
function placeValueChoices(menu){
 const input=menu.previousElementSibling,style=getComputedStyle(input),rect=input.getBoundingClientRect();
 const viewport=document.documentElement;
 valueTextWidth.font=style.font;
 const prefix=input.value.slice(0,input.selectionEnd);
 const caret=rect.left+parseFloat(style.paddingInlineStart)+valueTextWidth.measureText(prefix).width-input.scrollLeft;
 const top=rect.bottom+4,bottom=rect.top-4;
 const below=viewport.clientHeight-top-8,above=bottom-8;
 const flip=below<36 && above>below;
 menu.style.setProperty('--value-menu-height',Math.max(0,flip ? above : below)+'px');
 const box=menu.getBoundingClientRect();
 menu.style.left=Math.max(8,Math.min(caret,rect.right,viewport.clientWidth-box.width-8))+'px';
 menu.style.top=(flip ? bottom-box.height : top)+'px';
}
function repositionValueChoices(event){
 const menu=document.querySelector('[data-value-choices]:popover-open');
 if(menu && menu!==event.target) placeValueChoices(menu);
}
document.addEventListener('scroll',repositionValueChoices,true);
addEventListener('resize',repositionValueChoices);
document.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || event.isComposing || !event.target.matches('.list-value-picker input')) return;
 const menu=event.target.nextElementSibling;
 if(!menu.matches(':popover-open')) return;
 event.preventDefault();event.stopPropagation();
 menu.hidePopover();
 event.target.setAttribute('aria-expanded','false');
 event.target.removeAttribute('aria-activedescendant');
},true);

function bindValuePicker(field,{label,id,mode,values,selected,change,create,writeText}){
 const pills=field.querySelector('[data-value-pills]'),input=pills.nextElementSibling,menu=input.nextElementSibling;
 input.id=id;menu.id=id+'-choices';
 input.setAttribute('aria-label',label);
 input.setAttribute('aria-controls',menu.id);
 menu.setAttribute('aria-label',label);
 const shown=()=>menu.matches(':popover-open');
 let options=[],active=0;
 const hide=()=>{
  menu.hidePopover();
  input.setAttribute('aria-expanded','false');
  input.removeAttribute('aria-activedescendant');
 };
 const highlight=(index,scroll=false)=>{
  const current=menu.children[index];
  if(!current) return;
  menu.children[active]?.setAttribute('aria-selected','false');
  current.setAttribute('aria-selected','true');
  input.setAttribute('aria-activedescendant',current.id);
  active=index;
  if(scroll) current.scrollIntoView({block:'nearest'});
 };
 const suggest=()=>{
  const query=input.value.trim();
  const chosen=new Set(selected().map(choice=>choice.value));
  options=values().filter(choice=>!chosen.has(choice.value))
   .map(choice=>({choice,match:matchPickerValue(choice.label,query)}))
   .filter(option=>option.match)
   .sort((one,two)=>one.match.rank-two.match.rank || one.choice.label.localeCompare(two.choice.label));
  const addition=create?.(input.value);
  if(addition) options.push({choice:addition,match:{marks:new Set()}});
  const nodes=options.map(({choice,match},index)=>{
   const option=document.createElement('div');
   option.role='option';option.id=menu.id+'-'+index;
   option.dataset.valueOption=choice.value;
   option.setAttribute('aria-selected','false');
   [...choice.label].forEach((letter,offset)=>{
    if(!match.marks.has(offset)){option.append(letter);return;}
    const mark=document.createElement('mark');mark.textContent=letter;option.append(mark);
   });
   return option;
  });
  menu.replaceChildren(...nodes);
  if(!nodes.length){hide();return;}
  if(!shown()) menu.showPopover();
  input.setAttribute('aria-expanded','true');
  menu.scrollTop=0;
  highlight(0);
  placeValueChoices(menu);
 };
 const select=choice=>{
  const next=mode==='one' ? [choice] : [...selected(),choice];
  const query=input.value;
  input.value='';writeText('');
  change(next,query);
  input.focus({preventScroll:true});hide();
 };
 const remove=value=>{
  input.focus({preventScroll:true});
  change(selected().filter(choice=>choice.value!==value));suggest();
 };
 field.addEventListener('mousedown',event=>{
  if(event.target.closest('[data-value-pill] button,[role=option]')) event.preventDefault();
 });
 field.addEventListener('click',event=>{
  const option=event.target.closest('[data-value-option]');
  if(option) select(options[[...menu.children].indexOf(option)].choice);
  const button=event.target.closest('[data-value-pill] button');
  if(button) remove(button.parentElement.dataset.valuePill);
 });
 input.addEventListener('input',()=>{writeText(input.value);suggest();});
 input.addEventListener('focus',suggest);
 input.addEventListener('blur',hide);
 input.addEventListener('click',()=>{if(!shown()) suggest();else placeValueChoices(menu);});
 input.addEventListener('keyup',event=>{
  if(shown() && ['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) placeValueChoices(menu);
 });
 input.addEventListener('keydown',event=>{
  if(event.isComposing) return;
  if(event.key==='ArrowDown' || event.key==='ArrowUp'){
   event.preventDefault();
   if(!shown()) suggest();
   else highlight(Math.max(0,Math.min(options.length-1,active+(event.key==='ArrowDown' ? 1 : -1))),true);
  }
  if(event.key==='Backspace' && !input.value && !event.repeat){
   const last=selected().at(-1);
   if(last){event.preventDefault();remove(last.value);}
  }
  if(event.key==='Enter'){
   event.preventDefault();
   if(!shown() && input.value) suggest();
   if(shown()) select(options[active].choice);
   else if(create && input.value) select({value:input.value});
  }
 });
 input.restoreValueChoice=value=>{
  if(value===null){hide();return;}
  const index=options.findIndex(option=>option.choice.value===value);
  if(index>=0) highlight(index,true);
  if(shown()) placeValueChoices(menu);
 };
 return (text=input.value)=>{
  const textChanged=input.value!==text;
  if(textChanged) input.value=text;
  const choices=selected();
  const previous=[...pills.children];
  if(choices.length!==previous.length || choices.some(({value,label},index)=>
     previous[index].dataset.valuePill!==value || previous[index].firstElementChild.textContent!==label)){
   pills.replaceChildren(...choices.map(({value,label})=>{
    const pill=valuePickerTemplate.querySelector('[data-value-pill]').cloneNode(true);
    pill.dataset.valuePill=value;pill.firstElementChild.textContent=label;
    pill.lastElementChild.setAttribute('aria-label','Remove '+label);
    return pill;
   }));
  }
  if(textChanged && document.activeElement===input) suggest();
  else if(shown()) placeValueChoices(menu);
 };
}
function bindListTags(){
 const chips=content.querySelector('#list-tag [data-tag-filter-chips]');
 const choose=tag=>setListTagSelection([...new Set([...selectedTags,tag])]);
 chips.addEventListener('click',event=>{
  const chip=event.target.closest('[data-tag-filter],[data-tag-all]');
  if(!chip) return;
  const tag=chip.dataset.listTag;
  setListTagSelection(chip.hasAttribute('data-tag-all') ? [] : selectedTags.includes(tag)
   ? selectedTags.filter(value=>value!==tag) : [...selectedTags,tag]);
 });
 content.addEventListener('click',event=>{
  const chip=event.target.closest('[data-tag-row]');
  if(chip) choose(chip.dataset.listTag);
  const remove=event.target.closest('.list-row [data-tag-remove]');
  const item=remove?.closest('[data-list-item]');
  if(item) void queueTagSave(item.dataset.key,'remove-tag',remove.dataset.listTag);
 });
 content.addEventListener('focusin',event=>{
  const item=event.target.closest?.('.list-row [data-tag-input]')?.closest('[data-list-item]');
  if(item) mountTagEditor(item);
 });
}
// L1018: the Filter line has an Owner pill and a Tag pill. Each pill opens a pop-up to select or type a value.
let openPicker='',pickerText='';
const pickerChoiceSelector='[data-filter-value],[data-tag-all],[data-tag-filter]';
function pickerChoiceName(choice){
 const label=choice.querySelector('[data-tag-label]');
 if(label) return label.textContent.trim();
 return [...choice.childNodes].filter(node=>node.nodeName!=='B').map(node=>node.textContent).join('').trim();
}
function matchPickerChoices(picker,text){
 const words=text.trim().toLowerCase();
 for(const choice of picker.querySelectorAll(pickerChoiceSelector))
  choice.toggleAttribute('data-picker-miss',Boolean(words) && !pickerChoiceName(choice).toLowerCase().includes(words));
}
function showPicker(name,{focus=false}={}){
 openPicker=name;
 if(!name) pickerText='';
 for(const picker of content.querySelectorAll('[data-picker]')){
  const shown=picker.dataset.picker===name,pop=picker.querySelector('[data-picker-pop]');
  const input=pop.querySelector('[data-picker-input]');
  picker.querySelector('[data-picker-open]').setAttribute('aria-expanded',String(shown));
  if(!shown){
   if(pop.hidden) continue;
   pop.hidden=true;input.value='';matchPickerChoices(picker,'');
   continue;
  }
  input.value=pickerText;matchPickerChoices(picker,pickerText);
  pop.hidden=false;
  pop.style.removeProperty('left');
  const box=pop.getBoundingClientRect(),edge=document.documentElement.clientWidth-16;
  if(box.right>edge) pop.style.left=Math.max(16-box.left,edge-box.right)+'px';
  if(focus) input.focus({preventScroll:true});
 }
}
function showFilterPills(){
 const setPill=(picker,value,count,selected)=>{
  const shown=picker.querySelector('[data-picker-value]'),total=picker.querySelector('[data-picker-count]');
  if(shown.textContent!==value) shown.textContent=value;
  if(total.textContent!==String(count)) total.textContent=count;
  picker.toggleAttribute('data-picker-selected',selected);
  picker.querySelector('[data-picker-clear]').hidden=!selected;
 };
 const owners=content.querySelector('#list-owner');
 const owner=owners.querySelector('[aria-pressed="true"]') ?? owners.querySelector('[data-filter-value="all"]');
 setPill(content.querySelector('[data-picker="owner"]'),pickerChoiceName(owner),owner.dataset.filterCount,
  owner.dataset.filterValue!=='all');
 const tags=[...selectedTags].sort();
 setPill(content.querySelector('[data-picker="tag"]'),tags.join(', ') || 'All',
  tags.length ? selectedTagCount : tagAllCount,tags.length>0);
}
function bindFilterPickers(){
 for(const picker of content.querySelectorAll('[data-picker]')){
  const name=picker.dataset.picker,open=picker.querySelector('[data-picker-open]');
  const pop=picker.querySelector('[data-picker-pop]'),input=pop.querySelector('[data-picker-input]');
  const close=()=>{showPicker('');open.focus({preventScroll:true});};
  open.addEventListener('click',()=>showPicker(openPicker===name ? '' : name,{focus:true}));
  picker.querySelector('[data-picker-clear]').addEventListener('click',()=>{
   if(name==='tag') setListTagSelection([]);
   else content.querySelector('#list-owner [data-filter-value="all"]').click();
   showPicker('');open.focus({preventScroll:true});
  });
  input.addEventListener('input',()=>{pickerText=input.value;matchPickerChoices(picker,input.value);});
  pop.addEventListener('click',event=>{if(event.target.closest(pickerChoiceSelector)) queueMicrotask(close);});
  pop.addEventListener('keydown',event=>{
   if(event.isComposing) return;
   const shown=[...pop.querySelectorAll(pickerChoiceSelector)].filter(choice=>!choice.hasAttribute('data-picker-miss'));
   if(event.key==='Escape'){event.preventDefault();event.stopPropagation();close();}
   else if(event.key==='Enter' && event.target===input){
    event.preventDefault();
    const words=input.value.trim().toLowerCase();
    (shown.find(choice=>pickerChoiceName(choice).toLowerCase()===words) ?? shown[0])?.click();
   }
   else if(event.key==='ArrowDown' && event.target===input && shown.length){event.preventDefault();shown[0].focus();}
  });
  picker.addEventListener('focusout',event=>{
   if(openPicker===name && event.relatedTarget && !picker.contains(event.relatedTarget)) showPicker('');
  });
 }
 showFilterPills();
 if(openPicker) showPicker(openPicker);
}
document.addEventListener('pointerdown',event=>{
 if(openPicker && !event.target.closest?.('[data-picker="'+openPicker+'"]')) showPicker('');
});
function listTagEditor(item){return item?.querySelector('.list-row [data-tag-editor]');}
function pendingTags(key,item=rowIn(content,key)){
 const tags=new Set(listTags(item));
 for(const edit of tagSaves.get(key)?.edits ?? []){
  const tag=normalizeListTag(edit.words);
  if(edit.action==='remove-tag') tags.delete(tag);
  else if(tag && tag!=='none' && !edit.words.includes(',') && !tagControlOrSurrogate.test(edit.words)) tags.add(tag);
 }
 return [...tags];
}
function showTagEditorStatus(key,editor=listTagEditor(rowIn(content,key))){
 if(!editor) return;
 const status=editor.querySelector('[data-tag-error]'),pending=editor.querySelector('[data-tag-pending]');
 const error=tagErrors.get(key) ?? '';
 const count=tagSaves.get(key)?.edits.length ?? 0;
 status.textContent=error;
 status.hidden=!error;
 pending.textContent=count===1 ? 'Saving tag…' : count ? count+' tag edits pending.' : '';
 pending.hidden=!count;
}
function tagRows(key){
 const overlay=activeListCard?.item;
 return [rowIn(content,key),overlay?.dataset.key===key ? overlay : null].filter(Boolean);
}
function syncTagEditors(key){
 for(const item of tagRows(key)){
  showTagEditorStatus(key,listTagEditor(item));
  const editor=item.querySelector('[data-open-tag-editor]');
  if(editor){
   showTagEditorStatus(key,editor);
   editor.drawTags(tagDrafts.get(key)?.text ?? '');
  }
 }
}
function mountOpenTagEditor(item){
 if(!item) return;
 const cell=item.querySelector('[data-label="Item"]');
 const current=cell.querySelector('[data-open-tag-editor]');
 if(item.dataset.state==='Closed'){current?.remove();return;}
 if(current?.drawTags) return;
 current?.remove();
 const editor=document.querySelector('#list-open-tag-editor').content.firstElementChild.cloneNode(true);
 const field=valuePickerTemplate.firstElementChild.cloneNode(true),input=field.querySelector('input');
 const key=item.dataset.key,id=item.querySelector('.list-toggle').id+'-tags';
 const option=tag=>({value:tag,label:tag});
 const selected=()=>pendingTags(key,item).map(tag=>({value:tag,label:tag.startsWith('#') ? tag : '#'+tag}));
 input.placeholder='+ tag';
 input.value=tagDrafts.get(key)?.text ?? '';
 const status=editor.querySelector('[data-tag-error]'),pending=editor.querySelector('[data-tag-pending]');
 status.id=id+'-error';pending.id=id+'-pending';
 input.setAttribute('aria-describedby',status.id+' '+pending.id);
 editor.prepend(field);cell.append(editor);
 editor.addEventListener('click',event=>event.stopPropagation());
 editor.drawTags=bindValuePicker(field,{
  label:'Edit item tags',id,mode:'many',values:()=>[...tagCatalog].map(option),selected,
  create:text=>{
   const tag=normalizeListTag(text);
   if(tag && tag!=='none' && !text.includes(',') && !tagControlOrSurrogate.test(text) &&
      !tagCatalog.has(tag) && !pendingTags(key,item).includes(tag))
    return {value:text,label:'Create "'+tag+'"'};
  },
  change:(next,query)=>{
   const before=selected();
   const added=next.find(choice=>!before.some(old=>old.value===choice.value));
   if(added) void queueTagSave(key,'add-tag',added.value,{query});
   else{
    const removed=before.find(choice=>!next.some(value=>value.value===choice.value));
    if(removed) void queueTagSave(key,'remove-tag',removed.value);
   }
  },
  writeText:text=>{
   tagDrafts.set(key,{text});
   tagErrors.delete(key);
   showTagEditorStatus(key,editor);
  },
 });
 input.addEventListener('focus',()=>{
  void Promise.resolve(loadListSignatures(key)).catch(()=>{});
 },{once:true});
 showTagEditorStatus(key,editor);
 editor.drawTags();
}
// List 1088: the Tags cell of each row holds the tag field; it binds at its first focus.
function mountTagEditor(item){
 const editor=listTagEditor(item);
 if(!editor || editor.dataset.tagBound==='true') return;
 editor.dataset.tagBound='true';
 const key=item.dataset.key,input=editor.querySelector('[data-tag-input]');
 input.id='list-tag-add-'+key;
 const status=editor.querySelector('[data-tag-error]'),pending=editor.querySelector('[data-tag-pending]');
 status.id=input.id+'-error';pending.id=input.id+'-pending';
 input.setAttribute('aria-describedby',status.id+' '+pending.id);
 input.value=tagDrafts.get(key)?.text ?? input.value;
 void Promise.resolve(loadListSignatures(key)).catch(()=>{});
 showTagEditorStatus(key,editor);
 bindTagField(editor.querySelector('.list-tag-field'),{
  currentTags:()=>pendingTags(key),choose:tag=>void queueTagSave(key,'add-tag',tag),
  removeLast:tag=>void queueTagSave(key,'remove-tag',tag),create:true,
  writeText:text=>{
   tagDrafts.set(key,{text});
   tagErrors.delete(key);
   showTagEditorStatus(key,editor);
  }
 });
}
function rowTag(tag){
 const pair=rowTagTemplate.firstElementChild.cloneNode(true);
 pair.dataset.rowTag=tag;
 const chip=pair.querySelector('[data-tag-row]'),remove=pair.querySelector('[data-tag-remove]');
 chip.dataset.listTag=tag;chip.querySelector('[data-tag-label]').textContent=tag;
 chip.setAttribute('aria-pressed',String(selectedTags.includes(tag)));
 remove.dataset.listTag=tag;
 remove.setAttribute('aria-label','Remove tag '+tag);remove.title='Remove tag '+tag;
 return pair;
}
function updateListTags(item,tags,keepFocus){
 if(tags.length) item.dataset.tags=JSON.stringify(tags);
 else delete item.dataset.tags;
 const editor=listTagEditor(item);
 if(!editor) return;
 let chips=editor.querySelector('[data-row-tags]');
 const refocus=keepFocus && chips?.contains(document.activeElement);
 if(tags.length){
  if(!chips){
   chips=document.createElement('div');
   chips.className='list-row-tags';
   chips.dataset.rowTags='';
   editor.prepend(chips);
  }
  chips.replaceChildren(...tags.map(rowTag));
 }else chips?.remove();
 if(refocus) editor.querySelector('[data-tag-input]').focus({preventScroll:true});
}
function moveTagDraft(key,nextKey){
 if(!nextKey || nextKey===key || !tagDrafts.has(key)) return;
 tagDrafts.set(nextKey,tagDrafts.get(key));
 tagDrafts.delete(key);
}
function restoreOpenTagFocus(input){
 const {selectionStart,selectionEnd,selectionDirection}=input;
 const menu=input.nextElementSibling;
 const choice=menu.matches(':popover-open') ? menu.querySelector('[aria-selected="true"]')?.dataset.valueOption : null;
 return item=>{
  const next=item?.querySelector('[data-open-tag-editor] [role="combobox"]');
  if(!next) return;
  next.focus({preventScroll:true});
  next.setSelectionRange(selectionStart,selectionEnd,selectionDirection);
  next.restoreValueChoice(choice);
 };
}
function installOverlaySnapshot(item,snapshot,view,install){
 const key=item.dataset.key,nextKey=snapshot.dataset.key;
 if(nextKey===key){install();return;}
 const editor=item.querySelector('[data-open-tag-editor]');
 const input=editor?.querySelector('[role="combobox"]');
 const pencilFocused=document.activeElement===item.querySelector('[data-edit-title]');
 const restoreFocus=input===document.activeElement ? restoreOpenTagFocus(input) : null;
 moveTagDraft(key,nextKey);
 unmountTitleControls(item);
 editor?.remove();
 item.dataset.key=nextKey;
 if('tags' in snapshot.dataset) item.dataset.tags=snapshot.dataset.tags;
 else delete item.dataset.tags;
 view.opened.delete(key);
 view.opened.add(nextKey);
 listTagEditor(item)?.replaceWith(listTagEditor(snapshot).cloneNode(true));
 install();
 mountTitleControls(item);
 mountOpenTagEditor(item);
 if(pencilFocused) (item.querySelector('[data-edit-title]') ?? item.querySelector('.list-toggle')).focus({preventScroll:true});
 restoreFocus?.(item);
}
function retainTagEditor(field,fresh){
 const editor=field?.closest('[data-tag-editor]');
 if(!editor) return;
 const item=editor.closest('[data-list-item]');
 const key=item.dataset.key,next=rowIn(fresh,key),incoming=listTagEditor(next);
 if(!incoming || incoming===editor) return;
 if(next.dataset.key!==key){
  moveTagDraft(key,next.dataset.key);
  return incoming.querySelector('[data-tag-input]');
 }
 incoming.replaceWith(editor);
 const tags=listTags(next);
 if(JSON.stringify(tags)!==JSON.stringify(listTags(item))) updateListTags(next,tags);
}
function placeUndoNotices(){
 for(const [notice,{key,fixed,row}] of undoItems){
  const place=row?.isConnected ? row : fixed && activeListCard?.item?.dataset.key===key
   ? reviewDialog.querySelector('[data-list-card-undo]') : undoNotices;
  if(notice.parentNode!==place) place.append(notice);
 }
}
function offerListUndo({key,fixed=false,text,ariaLabel,restore,failure,row=null}){
 const duration=Number(content.dataset.tagUndoSeconds)*1000;
 if(!duration) return;
 const notice=document.createElement('div'),label=document.createElement('span'),button=document.createElement('button');
 notice.className='list-tag-notice';
 if(fixed) notice.classList.add('list-action-notice');
 label.textContent=text;
 button.type='button';button.textContent='Undo';
 button.setAttribute('aria-label',ariaLabel);
 notice.append(label,button);
 undoItems.set(notice,{key,fixed,row});
 placeUndoNotices();
 const fade=notice.animate([{opacity:1},{opacity:1,offset:.5},{opacity:0}],{duration,fill:'forwards'});
 const remove=()=>{undoItems.delete(notice);notice.remove();row?.remove();publishListItemIdle();};
 void fade.finished.then(remove,remove);
 button.addEventListener('click',async()=>{
  if(button.disabled || fade.playState==='finished') return;
  button.disabled=true;fade.pause();
  if(await restore()){
   fade.cancel();
   return;
  }
  label.textContent=failure;
  button.disabled=false;fade.play();
 });
}
function freshListRequest(prefix){
 const nonce=Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join('');
 return prefix.replace(/\.[a-f0-9]{32}$/,'')+'.'+nonce;
}
function queueTagSave(key,action,tag,{undo=false,query=''}={}){
 const edit={action,words:tag,query};
 const draft=tagDrafts.get(key);
 const queue=tagSaves.get(key) ?? {tail:Promise.resolve(),edits:[]};
 tagSaves.set(key,queue);
 queue.edits.push(edit);
 tagErrors.delete(key);
 startListSave();
 syncTagEditors(key);
 queue.tail=queue.tail.then(()=>saveListTag(key,edit,draft,undo)).finally(()=>{
  queue.edits.shift();
  if(!queue.edits.length) tagSaves.delete(key);
  syncTagEditors(key);
  saving--;
  refreshAfterListSave(true);
 });
 return queue.tail;
}
async function readTagResult(response){
 const result=await response.json();
 if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
 if(!Array.isArray(result.tags) || !result.tags.every(tag=>typeof tag==='string'))
  throw new Error('The response has no saved tags.');
 return result;
}
async function saveListTag(key,edit,draft,undo){
 const {action,words,query}=edit;
 let signed,result,saved=false;
 try{
  const fields=loadListSignatures(key);
  const item=fields instanceof Promise ? await fields : fields;
  if(item && !item.edit) throw new Error('the List item is closed');
  signed=listActionFields(item,'edit');
  const body=new URLSearchParams({...signed,action,words,until:''});
  result=await readTagResult(await fetch(location.pathname,{method:'POST',body,signal:listRequestSignal()}));
  saved=true;
 }catch(error){
  let message=error.message;
  if(signed){
   const {keeper,id,request}=signed;
   const query=new URLSearchParams({'item-state':id,keeper});
   if(action==='remove-tag'){
    query.set('tag-removal-request',request);
    query.set('tag-removal',words);
   }
   try{
    result=await readTagResult(await fetch(location.pathname+'?'+query,{cache:'no-store',signal:listRequestSignal()}));
   }catch{
    message+=' The current tags could not be read.';
   }
  }
  if(tagSaves.get(key).edits.at(-1)===edit) tagErrors.set(key,message);
  if(query && tagDrafts.get(key)===draft && !result?.tags.includes(normalizeListTag(words)))
   tagDrafts.set(key,{text:query});
 }
 const tags=result?.tags;
 const item=rowIn(content,key),editor=listTagEditor(item);
 if(saved && action==='add-tag' && !undo && tagDrafts.get(key)===draft){
  tagDrafts.delete(key);
  if(editor) editor.querySelector('[data-tag-input]').value='';
 }
 if(tags) tableView.preserveRecordRowTop(()=>{
  for(const row of tagRows(key)) updateListTags(row,tags,listOwnsFocus());
  tableView.apply();
 });
 if(action==='remove-tag'){
  for(const tag of result?.removed_tags ?? []) offerListUndo({key,text:'Removed "'+tag+'".',
   ariaLabel:'Undo removal of '+tag,restore:()=>queueTagSave(key,'add-tag',tag,{undo:true}),
   failure:'Could not restore "'+tag+'".'});
 }
 return saved || Boolean(undo && tags?.includes(words));
}
"""


# Use the Python case-folding table for browser search.
SCRIPT = (page_frame.REFRESH_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT + page_frame.MOTION_SCRIPT + record_table.SCRIPT
          + page_frame.LIST_ROW_TOGGLE_SCRIPT
          + review_legacy.SHOW_ALIAS_SCRIPT
          + review_page.REVIEW_FORM_SCRIPT
          + record_table.DATE_TIME_SCRIPT + '''(() => {
''' + TAG_SCRIPT + '''
const newAnswerMarkup=''' + json.dumps(question_path.NEW_ANSWER_HTML) + ''';
const etaLines=new RegExp(''' + json.dumps("^" + ETA_LINES.pattern + "$") + r''');
function showEtaLines(span,text){
 const match=etaLines.exec(text);
 if(!match){span.textContent=text;return;}
 const date=document.createElement('b'),time=document.createElement('small');
 date.textContent=match[1];time.textContent=match[2];
 span.replaceChildren(date,' ',time);
}
const shows=''' + json.dumps(list(ListChip)) + r''';
const chipByState=''' + json.dumps({state.value: chip.value for state, chip in CHIP_BY_STATE.items()}) + r''';
const suggestedActions=''' + json.dumps({
    state.value: [[suggested_action(state, works_shown=works_shown, unread=unread)
                   for unread in (False, True)] for works_shown in (False, True)]
    for state in the_list.ItemState
}) + r''';
const showAliases=''' + json.dumps(SHOW_ALIASES) + r''';
const filterFacets=''' + json.dumps(FILTER_FACETS) + r''';
const staffFilters=''' + json.dumps(STAFF_FILTERS) + r''';
const linkRevealFields=''' + json.dumps(LINK_REVEAL_FIELDS) + r''';
const parkedSearchLabel=''' + json.dumps(PARKED_SEARCH_LABEL) + r''';
const stateSearchText=''' + json.dumps(STATE_SEARCH_TEXT) + r''';
const markSearchText=''' + json.dumps(MARK_SEARCH_TEXT) + r''';
const [foldRanges,searchCaseFold]=''' + json.dumps(
    (search_fold.RANGES, search_fold.EXCEPTIONS), ensure_ascii=False, separators=(",", ":")) + r''';
for(const [start,end,step,offset] of foldRanges)
 for(let point=start;point<=end;point+=step) searchCaseFold[point]=String.fromCodePoint(point+offset);
const normalizeWords=words=>words.trim().replace(/\r\n?/g,'\n').replace(/\0/g,'\ufffd')
 .replace(/[A-Z\u0080-\u{10ffff}]/gu,character=>searchCaseFold[character.codePointAt(0)] ?? character);
const repairWordWhitespace=''' + json.dumps(the_list.REPORT_WORD_WHITESPACE) + r''';
function normalizeRepairWords(words){
 let start=0,end=words.length;
 while(start<end && repairWordWhitespace.includes(words[start])) start++;
 while(end>start && repairWordWhitespace.includes(words[end-1])) end--;
 return words.slice(start,end);
}
const searchFields=Object.entries(''' + json.dumps(SEARCH_FIELDS) + r''').map(([field,pattern])=>
 [field,pattern && new RegExp(pattern)]);
const deliveryParking=''' + json.dumps(the_list.ParkUntilDelivered.DELIVERED) + r''';
const questionFromNate=''' + json.dumps(the_list.QuestionItemKind.FROM_NATE) + r''';
const markReadCloses=''' + json.dumps(MARK_READ_CLOSES_QUESTION) + r''';
const isParked=data=>data.parked==='true' || data.parked===deliveryParking;
const itemMarks=data=>JSON.parse(data.marks || '[]');
const chipByMark=''' + json.dumps(CHIP_BY_MARK) + r''';
const markTones=''' + json.dumps(MARK_TONES) + r''';
const primaryMarkByState=''' + json.dumps(PRIMARY_MARK_BY_STATE) + r''';
function primaryMark(state,marks){
 const mark=primaryMarkByState[state];
 return marks.includes(mark) ? mark : undefined;
}
const questionNeedsRead=data=>data.questionItem!==undefined &&
 (data.state==='Answered' || data.unreadAnswer==='true');
const chipFor=data=>{
 if(data.undoPending==='true' || data.sendHeld!==undefined) return;
 const parked=isParked(data) && data.askedAfterPark!=='true';
 const unreadAnswer=((data.questionItem!==undefined || data.unread==='true') && data.unreadAnswer==='true') ||
  data.unreadChange==='true';
 const marks=itemMarks(data);
 if(isQuestion(data)) return questionChipFor(data,parked,unreadAnswer);
 if(data.state==='Closed') return 'closed';
 if(data.openFollowup==='true' && !parked) return chipByMark[primaryMark(data.state,marks)] ?? 'working';
 if(marks.includes('New answer') && (unreadAnswer || !parked)) return 'answered';
 if(unreadAnswer || data.openAsk==='true') return 'needs-me';
 return parked ? 'parked' : (chipByMark[marks[0]] ?? chipByState[data.state]);
};
// Item 1037: the same rule as question_chip on the server.
const questionType=''' + json.dumps(type_value(the_list.ItemType.QUESTION)) + r''';
const isQuestion=data=>data.itemType===questionType || data.questionItem!==undefined;
function questionChipFor(data,parked,unreadAnswer){
 if(data.state==='Closed') return unreadAnswer ? 'answered' : 'closed';
 if(data.openFollowup==='true' && !parked) return 'answering';
 if(unreadAnswer || itemMarks(data).includes('New answer') ||
    data.state==='Answered' || data.state==='Delivered') return 'answered';
 if(parked) return 'parked';
 return data.openAsk==='true' || itemMarks(data).includes('Needs me') ? 'question' : 'answering';
}
const questionPills=''' + json.dumps({chip.value: [chip.label, tone] for chip, tone in QUESTION_PILLS.items()}) + r''';
const questionChips=new Set(''' + json.dumps([chip.value for chip in QUESTION_CHIPS]) + r''');
const questionTypeChips=new Set(''' + json.dumps([chip.value for chip in QUESTION_TYPE_CHIPS]) + r''');
/** Show the chip in the state pill of an open question item. */
function showQuestionPill(item){
 if(itemMarks(item.dataset).length) return;
 const pill=questionPills[chipFor(item.dataset)];
 if(!pill) return;
 const badge=item.querySelector('.list-row .list-state');
 badge.textContent=pill[0];
 badge.className='list-state '+pill[1];
}
/** Show the question chips only where a question item can be, as show_chips does. The selected chip always shows. */
function showQuestionChips(type){
 const row=filterControl.row(content,'show');
 for(const button of filterControl.buttons(row)){
  const value=filterControl.value(button);
  if(value==='all' || button.getAttribute('aria-pressed')==='true'){button.hidden=false;continue;}
  button.hidden=questionRuleHides(button,type);
 }
}
/** Hide a chip by the question rule of show_chips: by Type Question, or a question chip at zero. */
function questionRuleHides(button,type){
 const value=filterControl.value(button);
 return type===questionType ? !questionTypeChips.has(value)
  : questionChips.has(value) && button.dataset.filterCount==='0';
}
/** Keep a selected Show chip that the question rule hides; another hidden chip falls back to All. */
function questionChipKept(show,type){
 // A refresh renders the Show row with no selection, so a chip at zero arrives hidden.
 // showQuestionChips shows the kept chip again.
 const button=filterControl.buttons(filterControl.row(content,'show')).find(button=>filterControl.value(button)===show);
 return Boolean(button) && questionRuleHides(button,type);
}
let content=document.querySelector('[data-list]');
const studioStatus=content.querySelector('[data-page-status]');
const studioPath=''' + json.dumps(studio_page.PAGE_PATH) + r''';
const studioDeltaHeader=''' + json.dumps(studio_page.DELTA_HEADER) + r''';
const studioDeltaMedia=''' + json.dumps(studio_page.DELTA_MEDIA) + r''';
let listSaveVersion=0,shownVersion=null;
function studioTable(list){return list?.querySelector('table[aria-label="The List"]');}
function readStudioRows(table){
 return Array.from(table.tBodies,row=>[row.dataset.key,{row:document.importNode(row,true),order:Number(row.dataset.order)}]);
}
function studioRows(list,etag){
 const table=etag && location.pathname===studioPath && studioTable(list);
 return table ? new Map(readStudioRows(table)) : null;
}
function studioVersion(etag,facts,rows){return etag ? {etag,facts,rows,saveVersion:listSaveVersion} : null;}
function hiddenListControl(control){
 return control.closest('[data-list-item][hidden],[data-list-item] [data-detail][hidden],[data-record-motion]');
}
/** @type {{item: HTMLTableSectionElement, latest: HTMLTableSectionElement, session: number, revision: string} | undefined} */
let pendingStudioQuestionUpdate;
const listAliases=new WeakMap();
function resolveListKey(list,key){return listAliases.get(list)?.get(key) ?? key;}
function decodeListKeys(list){
 listAliases.set(list,new Map(Object.entries(JSON.parse(list.dataset.itemAliases || '{}'))));
 for(const row of list.querySelectorAll('[data-list-item][data-key*="%"]'))
  row.dataset.key=decodeURIComponent(row.dataset.key);
}
decodeListKeys(content);
const inlineHost=content.hasAttribute('data-inline-list-item') ? window.frameElement : null;
let pendingInlineRepairDeliveries=0;

const actionPath=content.dataset.listPath || location.pathname;
const goPath=''' + json.dumps(go_ledger.GO_PATH) + r''';
const closedFilterRows=list=>JSON.parse(list.dataset.closedRows || '[]');
// Item 1009: the Settings switch; when it is off, a closed item shows only while a link or the reader opens it.
const closedShown=()=>content.dataset.showClosed!=='false';
const closedHidden=data=>!closedShown() && chipFor(data)==='closed' &&
 data.key!==tableView.linkedItem && !tableView.opened.has(data.key);
let closedKeys=new Set(closedFilterRows(content).map(row=>row.key));
// Until the Closed rows load, the filters count them from their filter values.
let closedPending=pendingClosedRows(content),closedRowsRead=null,closedRowsVersion='',closedRowsFailed=false;
// Item 713: the page reads the Closed rows only when one can show; the last table filter tells which.
let closedRowsSelection=null,closedRowsLoaded=false,closedRowsEndSeen=false;
function pendingClosedRows(list){
 const present=new Set(Array.from(list.querySelectorAll('[data-list-item]'),row=>row.dataset.key));
 return closedFilterRows(list).filter(row=>!present.has(resolveListKey(list,row.key))).map(dataset=>({dataset}));
}
function firstContentfulPaint(){
 const painted=()=>performance.getEntriesByName('first-contentful-paint').length>0;
 return new Promise(done=>{
  const after=()=>setTimeout(done,0);
  // A hidden page paints nothing until it shows.
  if(painted() || document.visibilityState==='hidden' || typeof PerformanceObserver!=='function') return after();
  const observer=new PerformanceObserver(()=>{
   if(!painted()) return;
   observer.disconnect();after();
  });
  observer.observe({type:'paint'});
 });
}
async function readClosedRows(list){
 try{
  const response=await fetch(list.dataset.closedRowsUrl,{cache:'no-store',signal:listRequestSignal()});
  if(response.ok) return await response.text();
 }catch(_){}
 return undefined;
}
function loadClosedRows(){
 const list=content;
 if(!list.dataset.closedRowsUrl || closedRowsRead || list.dataset.closedVersion===closedRowsVersion) return closedRowsRead;
 // A List with no Closed items has no rows to read.
 if(!closedFilterRows(list).length){
  closedRowsFailed=false;closedRowsVersion=list.dataset.closedVersion;
  return null;
 }
 closedRowsRead=(async()=>{
  const signatureRevision=++listSignatureRevision;
  const markup=await readClosedRows(list);
  // Add the rows after the first contentful paint, so that paint never waits for them.
  await firstContentfulPaint();
  if(list!==content) return;
  closedRowsFailed=markup===undefined;
  if(closedRowsFailed){
   // A link to a closed item now shows its notice; the next refresh reads the rows again.
   // Only that link needs the redraw, which stops each row motion.
   if(closedKeys.has(tableView.linkedItem)) tableView.preserveRecordRowTop(()=>tableView.apply(false));
   return;
  }
  const rows=document.createElement('template');
  rows.innerHTML='<table>'+markup+'</table>';
  stampListSignatures(rows.content,signatureRevision);
  const table=list.querySelector('.list-table table');
  const linked=tableView.linkedItem;
  // A link clicked before this read names a row that arrives now; the page goes to it.
  const linkedArrives=Boolean(linked && closedKeys.has(linked) && !rowIn(list,linked));
  for(const row of rows.content.querySelectorAll('[data-list-item]')){
   if(row.dataset.key.includes('%')) row.dataset.key=decodeURIComponent(row.dataset.key);
   if(!closedKeys.has(row.dataset.key)) continue;
   const existing=rowIn(list,row.dataset.key);
   row.dataset.closedRow='';
   // The open row keeps its card; the server rows of linked items are already current.
   if(!existing) table.append(row);
   else if(existing.hasAttribute('data-closed-row') && existing!==tableView.openItem) existing.replaceWith(row);
  }
  closedPending=[];closedRowsLoaded=true;
  closedRowsVersion=list.dataset.closedVersion;
  // A link that named a closed item before its row loaded opens the item now.
  if(linkedArrives || linked && closedKeys.has(linked) && !tableView.opened.has(linked))
   tableView.followItemLink({inheritFilters:true});
  else tableView.preserveRecordRowTop(()=>tableView.apply(false));
 })().finally(()=>{closedRowsRead=null;});
 return closedRowsRead;
}
// A Closed row can show under the Closed chip, for a search or a link, when no open row matches,
// or under All when the reader reaches the end of the open rows.
function closedRowsShown(){
 if(!closedRowsSelection || !closedPending.length) return false;
 const {active,matches,count}=closedRowsSelection;
 if(closedKeys.has(tableView.linkedItem) || [...active.keys].some(key=>closedKeys.has(key))) return true;
 if(!closedShown() || !closedPending.some(entry=>matches(entry,active))) return false;
 return active.show==='closed' || Boolean(active.query) || count===0 || closedRowsEndSeen;
}
// Rows that the page read once stay current on each new version.
// A row that closed on this page stays in place until the read replaces it.
function loadClosedRowsWhenShown(){
 if(closedRowsLoaded || content.querySelector('[data-closed-row]') || closedRowsShown()) void loadClosedRows();
}
const closedRowsEnd=typeof IntersectionObserver==='function' ? new IntersectionObserver(entries=>{
 if(!entries.some(entry=>entry.isIntersecting)) return;
 closedRowsEndSeen=true;
 loadClosedRowsWhenShown();
},{rootMargin:'0px 0px 100% 0px'}) : null;
if(!closedRowsEnd) closedRowsEndSeen=true;
// Watch a mark after the table, so the rows read before the reader sees the end.
function watchClosedRowsEnd(){
 const table=content.querySelector('.list-table');
 if(!closedRowsEnd || !table) return;
 closedRowsEnd.disconnect();
 const end=document.createElement('div');
 end.dataset.closedRowsEnd='';
 table.after(end);
 closedRowsEnd.observe(end);
}
// A refresh keeps each Closed row it already has, also a row that just closed; a new version reads them again.
function keepClosedRows(fresh){
 const table=fresh.querySelector('.list-table table');
 const closed=new Set(closedFilterRows(fresh).map(row=>row.key));
 const present=new Set(Array.from(fresh.querySelectorAll('[data-list-item]'),row=>row.dataset.key));
 for(const row of content.querySelectorAll('[data-list-item]')){
  if(!closed.has(row.dataset.key) || present.has(resolveListKey(fresh,row.dataset.key))) continue;
  row.dataset.closedRow='';
  table.append(row);
  present.add(row.dataset.key);
 }
}
const clearsAwaitingSnapshot=new Set();
const prioritySaves=new Set();
const signedClearButtons=new WeakSet();
const knownPriorityButtons=new WeakSet();
const closingListForms=new WeakSet();
let saving=0,refreshNeeded=false;
function listRequestSeconds(){
 return Number(content.dataset.requestTimeoutSeconds);
}
function listRequestSignal(){
 return AbortSignal.timeout(listRequestSeconds()*1000);
}
function startListSave(){
 saving++;listSaveVersion++;pageRefresh.abandon();
}
function priorityButton(form){
 return form?.querySelector('button:is([value="top"],[value="clear-top"])');
}
function syncPriorityButton(item,form){
 const button=priorityButton(form);
 if(!button) return;
 if(!knownPriorityButtons.has(button)){
  knownPriorityButtons.add(button);
  if(button.value==='clear-top') signedClearButtons.add(button);
 }
 const top=Boolean(item.querySelector('.list-top-mark'));
 button.value=top ? 'clear-top' : 'top';
 button.textContent=top ? 'Clear top priority' : 'Make top priority';
 button.disabled=closedKeys.has(item.dataset.key) || clearsAwaitingSnapshot.has(item.dataset.key) ||
  closingListForms.has(form) || prioritySaves.has(item.dataset.producer) ||
  (top && (!signedClearButtons.has(button) || Boolean(form.dataset.sending)));
}
function priorityBand(producer){
 return content.querySelector('[data-top-band='+CSS.escape('staff:'+producer)+']');
}
function priorityBandNumber(band){
 const link=band?.querySelector('.list-top-link');
 return link && new URLSearchParams(link.hash.slice(1)).get('item')?.match(/\/L(\d+)$/)?.[1];
}
function showPriorityBand(producer,next){
 const previous=priorityBand(producer);
 const link=previous?.querySelector('.list-top-link'),replacement=next?.querySelector('.list-top-link');
 const focused=link && link===document.activeElement && listOwnsFocus();
 if(previous && next) previous.replaceWith(next);
 else if(previous) previous.remove();
 else if(next) content.querySelector('[data-top-band="none"]').before(next);
 if(focused){
  const matching=link.hash===replacement?.hash && replacement.getClientRects().length;
  (matching ? replacement : content.querySelector('#list-search')).focus({preventScroll:true});
 }
}
function previewPriorityBand(item){
 const band=content.querySelector('[data-top-item-band]').content.firstElementChild.cloneNode(true);
 band.dataset.topBand='staff:'+item.dataset.producer;
 const link=band.querySelector('[data-record-jump]');
 link.classList.add('list-top-link');
 const title=item.querySelector('[data-label="Item"] strong').textContent;
 const number=item.dataset.number,keeper=item.dataset.key.split('/')[0];
 link.href='#'+new URLSearchParams({item:keeper+'/L'+number});
 link.textContent='#'+number+' '+title;
 band.querySelector('.list-top-next').append(...item.querySelector('[data-label="Next step"]').cloneNode(true).childNodes);
 const eta=band.querySelector('small');
 eta.before(item.querySelector('.list-state').cloneNode(true));
 eta.textContent='ETA '+item.querySelector('.list-eta-text').textContent;
 return band;
}
function priorityRows(producer,numbers){
 const rows=new Set();
 for(const candidate of new Set(numbers)){
  if(!candidate) continue;
  const selector='[data-list-item][data-producer='+CSS.escape(producer)+'][data-number="'+CSS.escape(candidate)+'"]';
  for(const row of content.querySelectorAll(selector)) rows.add(row);
  if(activeListCard?.item?.matches(selector)) rows.add(activeListCard.item);
 }
 return rows;
}
function syncPriorityRows(rows,topNumber){
 for(const row of rows){
  const mark=row.querySelector('.list-top-mark');
  if(row.dataset.number!==topNumber || closedKeys.has(row.dataset.key)) mark?.remove();
  else if(!mark){
   const flag=content.querySelector('[data-top-item-mark]')?.content.firstElementChild?.cloneNode(true);
   if(flag){
    flag.classList.add('list-top-mark');
    row.querySelector('[data-label="Item"] > :is([data-title-controls],strong)')?.before(flag);
   }
  }
  syncPriorityButton(row,recordDetails(row)?.querySelector('[data-feedback-form]'));
 }
}
function beginPrioritySave(item,action){
 const {producer,number}=item.dataset;
 const previous=priorityBand(producer),oldNumber=priorityBandNumber(previous);
 const preview=action==='top' ? previewPriorityBand(item) : null;
 const rows=priorityRows(producer,[number,oldNumber]);
 rows.add(item);
 const syncRows=()=>syncPriorityRows(rows,priorityBandNumber(priorityBand(producer)));
 prioritySaves.add(producer);
 showPriorityBand(producer,preview);
 syncRows();
 return {
  confirm(result){
   if(action!=='top' || priorityBand(producer)!==preview || closedKeys.has(item.dataset.key) ||
      typeof result.top_band_html!=='string') return;
   const band=new DOMParser().parseFromString(result.top_band_html,'text/html').querySelector('[data-top-band]');
   const savedProducer=band?.dataset.topBand.slice('staff:'.length);
   showPriorityBand(producer,savedProducer===producer ? band : previous);
   syncRows();
   if(savedProducer && savedProducer!==producer && !prioritySaves.has(savedProducer)){
    const oldTop=priorityBandNumber(priorityBand(savedProducer)),newTop=priorityBandNumber(band);
    showPriorityBand(savedProducer,band);
    syncPriorityRows(priorityRows(savedProducer,[oldTop,newTop]),newTop);
   }
  },
  finish(saved){
   prioritySaves.delete(producer);
   if(!saved && priorityBand(producer)===(preview ?? null)){
    const closed=[...rows].some(row=>row.dataset.number===oldNumber && closedKeys.has(row.dataset.key));
    if(!closed) showPriorityBand(producer,previous);
   }
   syncRows();
  }
 };
}
function clearItemPriorityDisplay(item,keeper){
 const target=keeper+'/L'+item.dataset.number;
 for(const link of content.querySelectorAll('[data-top-band] .list-top-link')){
  if(new URLSearchParams(link.hash.slice(1)).get('item')!==target) continue;
  const focused=link===document.activeElement && listOwnsFocus();
  link.closest('[data-top-band]').remove();
  if(focused) content.querySelector('#list-search').focus({preventScroll:true});
 }
 item.querySelector('.list-top-mark')?.remove();
 rowIn(content,item.dataset.key)?.querySelector('.list-top-mark')?.remove();
}
function listOverlayBlocksRefresh(){
 return activeListCard && !clearsAwaitingSnapshot.has(activeListCard.item?.dataset.key);
}
const overlayParkRefreshes=new WeakSet();
function refreshAfterOverlayPark(){
 const item=activeListCard?.item;
 if(saving || !item || !overlayParkRefreshes.has(item) || dateTimePickerOpen(recordDetails(item))) return;
 overlayParkRefreshes.delete(item);
 void pageRefresh.refresh(true);
}
function refreshAfterListSave(needed){
 publishListItemIdle();
 refreshNeeded ||= needed;
 if(saving) return;
 if(listOverlayBlocksRefresh()){refreshAfterOverlayPark();return;}
 if(savedReviews.size) void refreshSavedReview();
 else if(refreshNeeded || parkExpiryOwed) void pageRefresh.refresh(true);
}
let parkExpiryTimer,parkExpiryOwed=false;
const parkExpiryObserver=new MutationObserver(refreshAfterParkExpiry);
function parkPickerBlocksRefresh(){
 const open=dateTimePickerOpen(content);
 if(open && parkExpiryOwed)
  parkExpiryObserver.observe(content,{subtree:true,childList:true,attributes:true,attributeFilter:['hidden']});
 return open;
}
function refreshAfterParkExpiry(){
 if(parkPickerBlocksRefresh()) return;
 parkExpiryObserver.disconnect();
 refreshAfterListSave(false);
}
function scheduleParkExpiry({readAt},requestStarted){
 clearTimeout(parkExpiryTimer);
 parkExpiryObserver.disconnect();
 parkExpiryOwed=false;
 if(!content.dataset.parkDeadline) return;
 const expiresAt=requestStarted+(Number(content.dataset.parkDeadline)-readAt)*1000;
 const schedule=()=>{
  const delay=Math.ceil(expiresAt-performance.now());
  // The browser cannot schedule a timeout longer than a signed 32-bit integer.
  parkExpiryTimer=setTimeout(check,Math.max(0,Math.min(delay,2147483647)));
 };
 const check=()=>{
  if(performance.now()<expiresAt){schedule();return;}
  parkExpiryOwed=true;
  refreshAfterParkExpiry();
 };
 schedule();
}
const drafts=inlineHost?.listDrafts ?? new Map();
const repairRequests=(()=>{
 const records=new Map(),active=new Set();
 const namespace=location.origin+'/console/list-not-fixed-v1/';
 const storageError='The browser cannot store Not fixed. Check browser storage and try again.';
 let readable=true;
 function restore(key,serialized){
  if(serialized===null){records.delete(key);return;}
  const record=JSON.parse(serialized);
  if(typeof record?.payload?.body!=='string' || typeof record.payload.request!=='string' ||
     !/^[a-f0-9]{24}$/.test(record.hold) || typeof record.draft?.words!=='string') throw new Error(storageError);
  records.set(key,record);
  if(!drafts.has(key)) drafts.set(key,record.draft);
 }
 try{
  for(const name of Object.keys(sessionStorage)){
   if(name.startsWith(namespace)) restore(name.slice(namespace.length),sessionStorage.getItem(name));
  }
 }catch{readable=false;}
 addEventListener('storage',event=>{
  if(!event.key?.startsWith(namespace)) return;
  try{restore(event.key.slice(namespace.length),event.newValue);}catch{readable=false;}
  recordDetails(tableView.openItem)?.querySelector('[data-feedback-form]')?.syncRepair?.();
 });
 function stored(key){
  try{restore(key,sessionStorage.getItem(namespace+key));}catch{throw new Error(storageError);}
  return records.get(key);
 }
 function save(key,record){
  try{
   if(!readable) throw new Error(storageError);
   sessionStorage.setItem(namespace+key,JSON.stringify(record));
  }catch{throw new Error(storageError);}
  records.set(key,record);
 }
 function rememberDraft(key,draft){
  const record=records.has(key) ? stored(key) : undefined;
  if(record && (draft.stamp!==record.draft.stamp || draft.words!==record.draft.words || draft.until!==record.draft.until))
   save(key,{...record,draft:{words:draft.words,until:draft.until,stamp:draft.stamp}});
 }
 function update(key,id,changes){
  const record=stored(key);
  if(record?.payload.request===id) save(key,{...record,...changes});
 }
 function complete(key,id,delivered){
  const record=stored(key);
  if(record?.payload.request!==id) return false;
  try{sessionStorage.removeItem(namespace+key);}catch{throw new Error(storageError);}
  records.delete(key);
  const draft=drafts.get(key);
  const clearDraft=delivered && draft?.stamp===record.payload.stamp && draft.words===record.payload.words;
  if(clearDraft)
   drafts.set(key,{...draft,words:''});
  return clearDraft;
 }
 const receiptState=(result,id)=>result?.not_fixed_receipt?.request===id ? result.not_fixed_receipt.state : '';
 function deliveryResult(key,id,result){
  const delivered=receiptState(result,id)==='delivered' && !result.send_failure && !result.delivery_pending;
  return {result,delivered,clearDraft:delivered && complete(key,id,true)};
 }
 async function readStatus(url,body){
  const query=new URLSearchParams({'item-state':body.get('id'),keeper:body.get('keeper'),
   'not-fixed-request':body.get('request')});
  const signatureRevision=++listSignatureRevision;
  const response=await fetch(url+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  return response.ok ? await readListActionResult(response,signatureRevision) : null;
 }
 function begin(key,body,receiver,draft){
  const existing=stored(key);
  const draftFields={words:draft.words,until:draft.until,stamp:draft.stamp};
  if(existing){save(key,{...existing,draft:draftFields});return {payload:existing.payload,resume:true};}
  const payload={request:body.get('request'),body:body.toString(),receiver,words:draft.words,stamp:draft.stamp};
  const signatureRevision=++listSignatureRevision;
  save(key,{payload,hold:heldFetch.newId(),undoEndsRequest:true,accepted:false,draft:draftFields,
   signatureRevision,signatureOrigin:performance.timeOrigin});
  return {payload,resume:false};
 }
 async function send(key,url,hold,resume){
  const record=records.get(key),id=record.payload.request;
  if(active.has(key)) throw new Error('This Not fixed request is still sending.');
  active.add(key);
  let holdId=record.hold,undoEndsRequest=record.undoEndsRequest,accepted=record.accepted;
  const body=new URLSearchParams(record.payload.body);
  // A stored reply from an earlier page is older than the current page.
  const signatureRevision=record.signatureOrigin===performance.timeOrigin ? record.signatureRevision : -1;
  let showSaved;
  const saved=new Promise(resolve=>{showSaved=resolve;});
  function accept(){
   if(!accepted){update(key,id,{accepted:true});accepted=true;}
  }
  function pending(result){
   if(receiptState(result,id)!=='accepted' || !result.delivery_pending) return false;
   accept();
   showSaved({...result,signatureRevision});
   return true;
  }
  async function reply(response){
   const result=await response.json().catch(()=>null);
   const state=receiptState(result,id);
   if(response.ok && (state==='accepted' || state==='delivered')){
    result.signatureRevision=signatureRevision;
    accept();
    if(result.delivery_pending){
     // An older server could store a pending reply as the final hold result.
     const current=await readStatus(url,body).catch(()=>null);
     if(receiptState(current,id)==='delivered') return deliveryResult(key,id,current);
     result.delivery_pending=false;
    }
    update(key,id,{finished:true});
    return deliveryResult(key,id,result);
   }
   const refused=response.headers?.get('X-Send-Hold')==='refused' ||
    response.status>=400 && response.status<500 && result?.reason && !listHoldMissing(response,result);
   if(!accepted && (state==='refused' || refused)){
    complete(key,id,false);
    return {refusal:result.reason};
   }
   return {error:result?.reason || 'The Not fixed result is unavailable.'};
  }
  async function submit(){
   if(resume){
    let missing=false;
    if(!record.finished){
     try{
      const previous=await heldFetch.resume(holdId,{
       requestTimeoutSeconds:listRequestSeconds(),configuredUndoSeconds:Number(content.dataset.undoSeconds),
       onPending:pending});
      const outcome=await reply(previous);
      if(outcome.result || outcome.refusal) return outcome;
      missing=previous.status===404 && previous.headers.get('X-Send-Hold-Outcome')==='missing';
     }catch(error){
      if(!(error instanceof SendUndone) || undoEndsRequest) throw error;
     }
    }
    const current=await readStatus(url,body).catch(()=>null);
    const state=receiptState(current,id);
    if(state==='delivered') return deliveryResult(key,id,current);
    if(state==='accepted') accept();
    if(!accepted && state!=='absent') throw new Error('The Not fixed receipt is unavailable.');
    if(accepted || !missing) holdId=heldFetch.newId();
    undoEndsRequest=false;
    update(key,id,{hold:holdId,undoEndsRequest,finished:false});
   }
   const response=await hold.post(url,{method:'POST',body,requestTimeoutSeconds:listRequestSeconds(),
    allowUndo:!accepted,onPending:pending},record.payload.receiver,holdId);
   return await reply(response);
  }
  const delivery=submit().catch(error=>{
   if(error instanceof SendUndone){
    if(undoEndsRequest && !accepted){complete(key,id,false);throw error;}
    throw new Error('Undo canceled this retry. The original send is unconfirmed.');
   }
   throw error;
  }).finally(()=>active.delete(key));
  return await Promise.race([delivery,saved.then(result=>({result,delivered:false,clearDraft:false,delivery}))]);
 }
 return {get:key=>records.get(key),sending:key=>active.has(key),begin,rememberDraft,send};
})();
const unparkMessages={
 cleared:'Unparked',
 cleared_newer_parking_active:'The original Unpark cleared parking. A newer parking time is active',
 expired:'Parking time already expired',
 no_active_parking:'No active parking time to clear',
};
const studioActionPreviews={
 park:'Parked',unpark:'Unparked',read:'Marked read',schedule:'Scheduled',unschedule:'Unscheduled',
 'start-now':'Starting now',remove:'Run closed',works:'Works','not works':'Not fixed',
 tell:'Sending words',question:'Asking a question',answer:'Answered',later:'Parked'
};
const pendingUnparks=new Map();
function showPendingUnparkCounts(rows,active,matches){
 if(!pendingUnparks.size) return;
 const selection={...active,show:'all'};
 const changes=new Map();
 const add=(chip,amount)=>changes.set(chip,(changes.get(chip) ?? 0)+amount);
 const count=(data,amount)=>{
  if(!matches({dataset:data},selection)) return;
  add('all',amount);
  add(chipFor(data),amount);
 };
 for(const row of rows){
  if(!pendingUnparks.has(row.dataset.key)) continue;
  count(row.dataset,-1);
  count({...row.dataset,parked:'false'},1);
 }
 for(const button of filterControl.buttons(filterControl.row(content,'show'))){
  const change=changes.get(filterControl.value(button));
  if(change) filterControl.setCount(button,Number(button.dataset.filterCount)+change);
 }
}
function listItemLabel(item){
 return 'Item '+item.dataset.number+' · '+item.querySelector('[data-label="Item"] strong').textContent;
}
function studioActionFocus(view,form,button){
 const picker=button?.closest('[data-later-menu]');
 const focused=document.activeElement;
 if(!button || (focused!==button && !picker?.contains(focused) && !(picker && focused===document.body))) return;
 const key=view.openItem.dataset.key,session=view.openSession;
 const formSelector=form.matches('[data-feedback-form]') ? '[data-feedback-form]' : '[data-studio-question-card] [data-review-form]';
 const selector=picker ? '[data-later-toggle]' : 'button[value="'+CSS.escape(button.value)+'"]';
 return ()=>{
  const row=view.openItem,active=document.activeElement;
  if(row?.dataset.key!==key || view.openSession!==session || !listOwnsFocus() ||
     (active!==document.body && active!==button && !picker?.contains(active))) return;
  const detail=recordDetails(row);
  const current=detail.contains(form) ? form : detail.querySelector(formSelector);
  const target=!picker && current?.contains(button) ? button : current?.querySelector(selector);
  if(target?.matches(':enabled') && target.getClientRects().length) target.focus({preventScroll:true});
 };
}
function previewStudioAction(item,text,{parking=false,read=false}={}){
 const status=document.createElement('span');
 status.className='list-state';status.dataset.studioActionPreview='';status.setAttribute('role','status');
 status.textContent=text;
 status.toggleAttribute('data-preview-parking',parking);
 status.toggleAttribute('data-preview-read',read);
 item.querySelector('.list-row .list-state').after(status);
 return ()=>status.remove();
}
const listTokenRefusal='the List token does not match this page';
function listHoldMissing(response,result){
 return result?.hold_state===reviewHeldMissing || response.headers?.get('X-Send-Hold-Outcome')==='missing';
}
function unsentListWords(reason,words){
 if(!words?.trim()) return reason;
 return reason+(/[.!?]$/.test(reason) ? ' ' : '. ')+'Your words were not sent.';
}
function restoreEvidenceDetails(fresh){
 const opened=new Map();
 for(const details of content.querySelectorAll('.log-evidence[open]')){
  const key=recordFromDetail(details).dataset.key;
  if(!opened.has(key)) opened.set(key,new Set());
  opened.get(key).add(details.closest('[data-log-index]').dataset.logIndex);
 }
 if(!opened.size) return;
 for(const row of fresh.querySelectorAll('[data-list-item]')){
  const entries=opened.get(row.dataset.key);
  if(!entries) continue;
  for(const details of row.querySelectorAll('.log-evidence'))
   details.open=entries.has(details.closest('[data-log-index]').dataset.logIndex);
 }
}
function matchesWords(data,search){
 const marks=itemMarks(data);
 const state=primaryMark(data.state,marks) ?? data.state;
 const text=field=>field==='parkingLabel' ? (isParked(data) ? parkedSearchLabel : '') :
  field==='state' ? stateSearchText[state] :
  field==='marks' ? marks.map(mark=>markSearchText[mark]).join(' ') : data[field] || '';
 return searchFields.some(([field,pattern])=>pattern && text(field).includes(search.replace(pattern,''))) ||
  fuzzyMatches(search,searchFields.map(([field])=>text(field)));
}
function hasNewAnswer(data){
 return data.unreadAnswer==='true' || data.unreadChange==='true' || itemMarks(data).includes('New answer');
}
function syncSuggestedAction(item,form){
 const data=item.dataset;
 const worksShown=Boolean(form.querySelector('.list-repair-actions:not([hidden]) [value="works"]:not([hidden])'));
 const unread=Boolean(form.querySelector('[value="read"]')) && (data.unread==='true' || hasNewAnswer(data));
 const action=suggestedActions[data.state]?.[Number(worksShown)][Number(unread)];
 for(const button of form.querySelectorAll('button:is([value="read"],[value="works"])')){
  button.toggleAttribute('data-suggested',button.value===action);
 }
}
function syncUnread(item,form,unread,unreadSort){
 item.dataset.unread=String(unread);
 const sortValues=JSON.parse(item.dataset.sortValues);
 sortValues[7]=Math.max(unread ? unreadSort : 0,Number(item.dataset.changeAnswerTime || 0));
 item.dataset.sortValues=JSON.stringify(sortValues);
 const state=item.querySelector('.list-row [data-label="State"]');
 const read=form?.querySelector('[value="read"]');
 const answerMark=state.querySelector('[data-new-answer]:not([data-item-mark])');
 // List 1088: New answer sits under the state; the row has no unread dot.
 if(!itemMarks(item.dataset).includes('New answer') &&
    (item.dataset.unreadChange==='true' ||
     (unread || item.dataset.questionItem!==undefined) && item.dataset.unreadAnswer==='true')){
  if(!answerMark) (state.querySelector('[data-list-waits]') ?? state.querySelector('.list-state'))
   .insertAdjacentHTML('afterend',newAnswerMarkup);
 }else answerMark?.remove();
 if(!form) return;
 const canRead=Boolean(listSignatures.get(item.dataset.itemId)?.feedback?.change_read) ||
  (item.dataset.questionItem!==undefined ? questionNeedsRead(item.dataset)
  : form.hasAttribute('data-waiting-actions')
   ? unread && (item.dataset.unreadDelivery==='true' || item.dataset.unreadAnswer==='true')
   : unread || hasNewAnswer(item.dataset));
 if(!canRead) read?.remove();
 if(canRead){
  const button=read ?? document.createElement('button');
  if(item.dataset.questionItem===questionFromNate && item.dataset.state==='Answered')
   button.setAttribute('aria-description',markReadCloses);
  else button.removeAttribute('aria-description');
  if(!read){
   button.name='action';button.value='read';button.textContent='Mark read';button.disabled=Boolean(form.dataset.sending);
   const remove=form.querySelector('[value="remove"]');
   if(remove) remove.after(button);
   else form.querySelector('.list-actions,.list-tell')?.prepend(button);
  }
 }
 syncSuggestedAction(item,form);
}
function installListDetail(item,view=tableView){
  const detail=recordDetails(item);
  if(!detail.childNodes.length || detail.querySelector('[data-list-loading]')){
   void loadListDetail(item,view);return;
  }
  rememberListSignatures(item,readListSignatures(detail));
  const form=detail.querySelector('[data-feedback-form]');
  mountTagEditor(item);
  if(!form) bindActionWordsRetries(item,form);
  void restoreSavedWordsRetries(item,detail.querySelector('[data-saved-words-retries]'));
  if(form && !form.retainDraft) bindFeedbackForm(form,view);
  for(const card of detail.querySelectorAll('[data-studio-question-card]')) if(!card.dataset.loaded) void loadStudioQuestion(item,card,view);
  for(const card of detail.querySelectorAll('[data-studio-change]')) bindLinkedChange(card,view);
  view.showDraftCopy(drafts.get(item.dataset.key)?.words,form?.elements.words?.type==='textarea');
}

const linkedChangeLoads=new WeakMap();
const linkedChangeForms=new WeakSet();
async function readLinkedChange(item,card){
 const query=new URLSearchParams({'change-card':card.dataset.studioChange,item:item.dataset.key});
 const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
 if(!response.ok) throw new Error('The change could not load.');
 return response.text();
}
function bindLinkedChange(card,view){
 const bound=linkedChangeLoads.get(card);
 if(bound){void bound();return;}
 const quickForm=card.querySelector('[data-change-quick]');
 const item=recordFromDetail(card),details=card.querySelector('details'),slot=card.querySelector('[data-change-card]');
 const active=()=>view.openItem===item && card.isConnected;
 const bindForm=()=>{
  const form=slot.querySelector('[data-review-form]');
  if(!form || linkedChangeForms.has(form)) return;
  linkedChangeForms.add(form);
  bindReviewForm(form,{zone:()=>content.dataset.zone,settings:()=>JSON.parse(content.dataset.parking),
                       send:(_action,data,_label,button)=>send(form,data,button)});
 };
 const load=async()=>{
  if(!active() || !details.open) return;
  if(slot.firstElementChild?.matches('.studio-change-card')){bindForm();return;}
  const session=view.openSession;
  if(slot.dataset.session===String(session)) return;
  slot.dataset.session=String(session);
  const current=()=>active() && view.openSession===session;
  slot.textContent='Loading the change…';
  try{
   const body=await readLinkedChange(item,card);
   if(!current() || !details.open) return;
   view.preserveRecordRowTop(()=>{slot.innerHTML=body;});
   if(view!==tableView) nameOverlayFields(item);
   bindForm();
  }catch(_){
   if(current()) slot.textContent='The change could not load. Close and open it to try again.';
  }finally{
   if(slot.dataset.session===String(session)) delete slot.dataset.session;
  }
 };
 linkedChangeLoads.set(card,load);
 details.addEventListener('toggle',()=>void load());
 const notice=card.querySelector('[data-change-notice]');
 const showNotice=text=>showActionFailure(notice,text);
 const quick=card.querySelectorAll('[data-change-verdict]:enabled');
 const send=async(form,data,button,control=button)=>{
  if(card.dataset.changeSaving || cardSubmitBlocked(form) || !active()) return;
  const key=card.dataset.studioChange;
  const draft=form===quickForm ? reviewDrafts.get(key)?.edit : rememberReviewDraft(form,true);
  const focus=control===document.activeElement ? control : null;
  const verdict=showPendingVerdict(control,form,{status:card.querySelector('.change-verdict'),notice,
   controls:[card.querySelector('.change-verdicts')],deliveryLabel:listItemLabel(item)});
  const hold=holdCard(card,undefined,{hideDuringUndo:false});
  let refresh=false;
  startListSave();
  showNotice('');
  const refused=async reason=>{
   refresh=true;
   showNotice(reason);
   if(view!==tableView) await refreshRefusedListOverlay(item,view,{changeKey:key,reason,focus});
  };
  await saveReviewAction(data,{
   url:reviewPagePath,form,hold,button,verdict,saveOnly:!button,
   sending:()=>{
    card.dataset.changeSaving='true';
    setCardSubmitting(form,true);quick.forEach(control=>control.disabled=true);
   },
   confirmedSave:result=>{
    refresh=true;
    if(draft) confirmReviewDraft(key,draft,confirmedReviewWords(data,result),form);
   },
   saved:()=>view===tableView ? undefined : refreshListOverlay(item,view),
   failed:refused,recover:refused,unconfirmed:showNotice,undone:showNotice,
   refreshVerdict:async()=>{
    refresh=true;
    if(view!==tableView){
     await refreshListOverlay(item,view,{focusButton:focus,changeKey:key}).catch(()=>{});
     return recordDetails(item).querySelector('[data-studio-change="'+CSS.escape(key)+'"] [data-change-notice]');
    }
   },
   deliveryFailed:reason=>{refresh=true;showNotice(reason);},
   displayFailed:()=>showNotice('Saved; the change could not refresh.'),
   finished:()=>{
    saving--;
    delete card.dataset.changeSaving;
    setCardSubmitting(form,false);
    form.syncSendLabels?.();
    quick.forEach(control=>control.disabled=false);
    refreshAfterListSave(refresh);
   },
  });
 };
 for(const button of quick) button.addEventListener('click',()=>{
  const action=button.dataset.changeVerdict,form=slot.querySelector('[data-review-form]') ?? quickForm;
  const data=form===quickForm
   ? new URLSearchParams({...JSON.parse(quickForm.dataset.changeQuick),outcome:action,feedback:reviewDraftWords(card.dataset.studioChange)})
   : reviewActionData(form,action);
  void send(form,data,action==='not works' ? button : undefined,button);
 });
 // Each open button shows the change card at its matching send button, with the comment box ready.
 for(const button of card.querySelectorAll('[data-change-open]:enabled')) button.addEventListener('click',async()=>{
  details.open=true;
  await load();
  const form=slot.querySelector('[data-review-form]');
  if(!form || !active()) return;
  form.querySelector(`button[name="outcome"][value="${button.dataset.changeOpen}"]`)?.scrollIntoView({block:'nearest'});
  form.querySelector('textarea')?.focus({preventScroll:true});
 });
 void load();
}

async function refreshListOverlay(item,view,{focusButton,changeKey,reason,snapshot,current}={}){
 if(view.openItem!==item) return;
 const request=view.startItemRequest(item.dataset.key);
 if(snapshot){
  const shown=recordDetails(item),incoming=recordDetails(snapshot);
  const previous=shown.querySelector('.list-changes'),next=incoming.querySelector('.list-changes');
  const form=shown.querySelector('[data-feedback-form]');
  const answersChanged=readListSignatures(shown)?.feedback?.change_read!==
   readListSignatures(incoming)?.feedback?.change_read;
  const changesChanged=previous?.dataset.changesRevision!==next?.dataset.changesRevision;
  const itemChanged=inlineHost && snapshot.dataset.listCardVersion!==item.dataset.listCardVersion;
  const replaceDetails=answersChanged || itemChanged || item.dataset.key!==snapshot.dataset.key;
  if(!replaceDetails && !changesChanged) return;
  const deferForPark=()=>{
   if(!dateTimePickerOpen(shown)) return false;
   overlayParkRefreshes.add(item);
   return true;
  };
  if(deferForPark()) return;
  if(next){
   const opened=openLinkedChanges(previous);
   // Keep the current fields editable until the refreshed cards are ready.
   await Promise.all([...next.querySelectorAll('[data-studio-change]')]
    .filter(card=>opened.has(card.dataset.studioChange)).map(async card=>{
     card.querySelector('[data-change-card]').innerHTML=await readLinkedChange(snapshot,card);
    }));
  }
  if(!current() || !view.currentItemRequest(request) || deferForPark()) return;
  const focused=document.activeElement;
  const readFocused=replaceDetails && focused===form?.querySelector('[value="read"]');
  const restoreFocus=(replaceDetails ? shown : previous)?.contains(focused) ? restoreFocusAfterRefresh() : null;
  const revision=replaceDetails ? snapshot.dataset.detailRevision : item.dataset.detailRevision;
  view.installOwnItemResult(request,revision,(row,detail)=>{
   restoreLinkedChanges(next,openLinkedChanges(previous));
   if(replaceDetails){
    form?.retainDraft?.();
    installOverlaySnapshot(row,snapshot,view,()=>{
     detail.replaceChildren(...incoming.childNodes);
     keepOpenLogs(detail);
     row.dataset.detailRevision=revision;
     row.dataset.listCardVersion=snapshot.dataset.listCardVersion;
     for(const name of ['unreadChange','changeAnswerTime','unreadAnswer','unreadDelivery','openQuestion',
         'waitingForAnswer','openAsk','openFollowup','questionUpdate']){
      if(name in snapshot.dataset) row.dataset[name]=snapshot.dataset[name];
      else delete row.dataset[name];
     }
     showListState(row,snapshot.dataset.state,snapshot.dataset.marks);
     syncUnread(row,null,snapshot.dataset.unread==='true',JSON.parse(snapshot.dataset.sortValues)[7]);
     installListDetail(row,view);
    });
    return;
   }
   if(!next){previous.remove();return;}
   if(previous) previous.replaceWith(next);
   else detail.querySelector('.list-item-fields')?.after(next);
   for(const card of next.querySelectorAll('[data-studio-change]')) bindLinkedChange(card,view);
  });
  restoreFocus?.();
  if(readFocused) recordDetails(item).querySelector('[data-feedback-form] [value="read"]')?.focus({preventScroll:true});
  return;
 }
 const [keeper,id]=item.dataset.key.split('/');
 const query=new URLSearchParams({'item-state':id,keeper});
 const signatureRevision=++listSignatureRevision;
 const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
 if(!response.ok) throw new Error();
 const result=await response.json();
 const {detail_html:text}=result;
 const revision=result.detail_closed ? 'action:closed' : result.detail_revision;
 if(typeof revision!=='string' || typeof text!=='string') throw new Error();
 if(!view.currentItemRequest(request)) return;
 const detail=recordDetails(item);
 const active=document.activeElement;
 const restoreButton=focusButton && (active===focusButton || active===document.body);
 const focusID=restoreButton ? focusButton.id : detail.contains(active) ? active.id : '';
 const form=detail.querySelector('[data-feedback-form]');
 if(typeof result.title==='string' && typeof result.title_sort==='string' &&
    item.querySelector('[data-label="Item"] strong').textContent!==result.title)
  showListTitle(item.dataset.key,result.title,result.title_sort);
 if(result.detail_closed) closedKeys.add(item.dataset.key);
 if(!result.detail_closed && form?.applySavedState) form.applySavedState(result,{hasDetail:true});
 else if(typeof result.item_state==='string') showListState(item,result.item_state,result.item_marks);
 installSavedListDetail(request,revision,text,{retainLinks:true,signatureRevision},view);
 const control=focusID ? document.getElementById(focusID) :
  restoreButton && !changeKey ? detail.querySelector('button[name="action"][value="'+CSS.escape(focusButton.value)+'"]') : null;
 control?.focus({preventScroll:true});
 if(changeKey){
  const card=detail.querySelector('[data-studio-change="'+CSS.escape(changeKey)+'"]');
  const notice=card?.querySelector('[data-change-notice]');
  if(notice) showActionFailure(notice,reason);
 }
}

async function refreshRefusedListOverlay(item,view,{changeKey,reason,focus}={}){
 try{await refreshListOverlay(item,view,{focusButton:focus,changeKey,reason});}
 catch(_){
  if(view.openItem!==item) return;
  const message=(reason ?? view.actionNotice(item))+' The item could not refresh.';
  if(changeKey){
   const card=recordDetails(item).querySelector('[data-studio-change="'+CSS.escape(changeKey)+'"]');
   const notice=card?.querySelector('[data-change-notice]');
   if(notice) showActionFailure(notice,message);
  }else view.showActionResult(item,undefined,'Item '+item.dataset.number,{kind:'failure',message});
 }
}

function showListState(item,value,marks=item.dataset.marks){
 item.dataset.state=value;
 if(marks!==undefined) item.dataset.marks=marks;
 if(value==='Closed' || value==='Delivered') item.dataset.marks='[]';
 const badge=item.querySelector('.list-row .list-state');
 const savedMarks=itemMarks(item.dataset);
 const primary=primaryMark(value,savedMarks);
 badge.textContent=primary ?? value;
 badge.className='list-state '+(markTones[primary] ?? (''' + json.dumps(STATE_TONES) + r'''[value] || 'muted'));
 const cell=badge.closest('[data-label="State"]');
 cell?.querySelectorAll('[data-item-mark]').forEach(pill=>pill.remove());
 let previous=badge;
 for(const mark of savedMarks){
  if(mark===primary) continue;
  const pill=document.createElement('span');
  pill.className='list-state '+markTones[mark];
  pill.textContent=mark;
  pill.dataset.itemMark='';
  if(mark==='New answer') pill.dataset.newAnswer='';
  previous.after(pill);
  previous=pill;
 }
 showQuestionPill(item);
 const note=item.querySelector('.list-row [data-state-note]');
 if(note) note.hidden=!savedMarks.includes(note.dataset.stateNote);
 const waits=cell?.querySelector('[data-list-waits]');
 if(waits) waits.hidden=!savedMarks.includes('Blocked');
 const sortValues=JSON.parse(item.dataset.sortValues);
 sortValues[4]=(primary ?? value).toLowerCase();
 item.dataset.sortValues=JSON.stringify(sortValues);
 return badge;
}

function openLinkedChanges(scope){
 return new Set(Array.from(scope?.querySelectorAll('[data-studio-change]:has(>details[open])') ?? [],
                          card=>card.dataset.studioChange));
}
function restoreLinkedChanges(scope,opened){
 for(const card of scope?.querySelectorAll('[data-studio-change]') ?? [])
  card.querySelector('details').open=opened.has(card.dataset.studioChange);
}
function isActiveStudioQuestion(item){
 return item?.hasAttribute('data-question-item') && item.dataset.state!=='Closed';
}
function hasStudioQuestionUpdate(item,next){
 if(!isActiveStudioQuestion(item) || !isActiveStudioQuestion(next) || next.dataset.unread!=='true') return false;
 const update=next.dataset.questionUpdate;
 return Boolean(update && update!==item.dataset.questionUpdate);
}
function studioQuestionUpdateIsPending(item){
 const pending=pendingStudioQuestionUpdate;
 return pending?.item===item && tableView.openItem===item && pending.session===tableView.openSession &&
  pending.revision===item.dataset.detailRevision;
}
function clearStudioQuestionUpdate(item){
 if(pendingStudioQuestionUpdate?.item!==item) return;
 pendingStudioQuestionUpdate=undefined;
 const detail=recordDetails(item);
 const toast=detail?.querySelector('[data-studio-question-update]');
 if(toast?.parentElement.hasAttribute('data-question-update-actions')) toast.parentElement.remove();
 else toast?.remove();
 const read=detail?.querySelector('[data-feedback-form] [value="read"]');
 if(read) read.disabled=Boolean(read.form.dataset.sending);
}
function offerStudioQuestionUpdate(item,latest){
 const detail=recordDetails(item);
 pendingStudioQuestionUpdate={item,latest,session:tableView.openSession,revision:item.dataset.detailRevision};
 if(!detail.querySelector('[data-studio-question-update]')){
  let actions=detail.querySelector('[data-feedback-form] .list-tell,[data-waiting-actions] .list-actions');
  if(!actions){
   actions=document.createElement('div');
   actions.className='list-tell';actions.dataset.questionUpdateActions='';
   detail.querySelector('[data-list-item-content]').append(actions);
  }
  const toast=document.createElement('div');
  toast.dataset.sendUndo='';toast.dataset.studioQuestionUpdate='';
  toast.innerHTML='<span role="status">New updates</span><button type="button">Show</button>';
  const show=toast.querySelector('button');
  show.addEventListener('click',()=>showStudioQuestionUpdate(item,show));
  actions.prepend(toast);
 }
 const read=detail.querySelector('[data-feedback-form] [value="read"]');
 if(read) read.disabled=true;
}
function markNewQuestionAnswers(shown,latest){
 const answerKey=marker=>{
  const section=marker.closest('[data-question],[data-filed-answer]');
  const answer=marker.parentElement.nextElementSibling;
  const words=answer?.matches('time') ? answer.nextElementSibling : answer;
  return JSON.stringify([section.dataset.question,section.dataset.filedAnswer,answer?.dateTime,words?.textContent]);
 };
 const selector='[data-question] .question-unread,[data-filed-answer] .question-unread';
 const previous=new Map([...shown.querySelectorAll(selector)].map(marker=>[answerKey(marker),marker.textContent]));
 for(const marker of latest.querySelectorAll(selector)){
  marker.textContent=previous.get(answerKey(marker)) ?? 'New';
 }
}
function showStudioQuestionUpdate(item,show){
 if(saving || !studioQuestionUpdateIsPending(item)) return;
 const latest=pendingStudioQuestionUpdate.latest;
 const shown=recordDetails(item),incoming=recordDetails(latest);
 const focus=show===document.activeElement;
 markNewQuestionAnswers(shown,incoming);
 keepRowBelowHeader(()=>{
  shown.querySelector('[data-feedback-form]')?.retainDraft?.();
  clearStudioQuestionUpdate(item);
  for(const {name} of [...item.attributes]) if(name!=='hidden' && !latest.hasAttribute(name)) item.removeAttribute(name);
  for(const {name,value} of latest.attributes) if(name!=='hidden') item.setAttribute(name,value);
  item.querySelector('.list-row').replaceWith(latest.querySelector('.list-row'));
  const revision=item.dataset.detailRevision;
  tableView.presentItemRevision(item,revision,renderListDetail(revision,incoming.innerHTML));
  if(!tableView.followItemLink({inheritFilters:true})) tableView.apply();
  if(focus && listOwnsFocus()){
   const target=tableView.openItem===item && shown.querySelector('[value="read"]:enabled');
   (target || item.querySelector('.list-toggle')).focus({preventScroll:true});
  }
 });
 void loadListCounts();
}
function releaseClosedQuestionUpdate(){
 const pending=pendingStudioQuestionUpdate;
 if(!pending || studioQuestionUpdateIsPending(pending.item)) return;
 const {item,latest,revision}=pending;
 clearStudioQuestionUpdate(item);
 if(!item.isConnected || tableView.openItem===item || item.dataset.detailRevision!==revision) return;
 const focused=item.contains(document.activeElement);
 latest.hidden=item.hidden;
 item.replaceWith(latest);
 if(focused) latest.querySelector('.list-toggle').focus({preventScroll:true});
 queueMicrotask(()=>{if(latest.isConnected) tableView.apply();});
}
async function loadStudioQuestion(item,card,view){
 if(card.dataset.loaded==='loading') return;
 const session=view.openSession;
 const current=()=>view.openItem===item && view.openSession===session && card.isConnected;
 const query=new URLSearchParams({body:card.dataset.studioQuestionCard,view:'studio-inline',item:item.dataset.key});
 const notice=card.querySelector('[data-send-status]');
 card.dataset.loaded='loading';
 try{
  const response=await fetch(reviewPagePath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  if(!response.ok) throw new Error('The item is unavailable.');
  const template=document.createElement('template');
  template.innerHTML=await response.text();
  const form=template.content.querySelector('[data-review-form]');
  if(!form) throw new Error('The item is unavailable.');
  if(!current()) return;
  view.preserveRecordRowTop(()=>card.replaceChildren(template.content));
  card.dataset.loaded='ready';
  if(view!==tableView) nameOverlayFields(item);
  bindStudioQuestion(item,card,form,view);
  showActionFailure(card.querySelector('[data-send-status]'),view.actionNotice(item));
 }catch(error){
  if(current()) showActionFailure(notice,view.actionNotice(item) || error.message);
 }finally{
  if(card.dataset.loaded==='loading') delete card.dataset.loaded;
 }
}
const studioLaterRequests=new Map();
function bindStudioQuestion(item,card,form,view){
 const showNotice=text=>showActionFailure(card.querySelector('[data-send-status]'),text);
 const send=async(action,data,_label,button)=>{
  if(view.openItem!==item || cardSubmitBlocked(form,view.rowFading(item.dataset.key))) return;
  const key=item.dataset.key;
  const draftKey=reviewFormKey(form),requestKey=JSON.stringify([key,draftKey]);
  let laterRequest=studioLaterRequests.get(requestKey);
  if(action==='later' && data.get('feedback').trim()){
   const until=data.get('later'),preset=button?.dataset.laterPreset;
   const fields=new URLSearchParams(data);
   // Use the preset name to find its original deadline.
   if(preset) fields.set('later',preset);
   const intent=fields.toString();
   if(laterRequest?.intent!==intent){
    laterRequest={intent,id:heldFetch.newId(),until};
    studioLaterRequests.set(requestKey,laterRequest);
   }
   data.set('later',laterRequest.until);
   data.set('request',laterRequest.id);
  }
  const clearLaterRequest=()=>{
   if(studioLaterRequests.get(requestKey)===laterRequest) studioLaterRequests.delete(requestKey);
  };
  const submittedDraft=rememberReviewDraft(form,true);
  const closes=action==='answer' || action==='later';
  const inPlace=!inlineHost && Object.hasOwn(studioActionPreviews,action);
  const restoreFocus=inPlace && studioActionFocus(view,form,button);
  const label=listItemLabel(item);
  const followDelivery=inlineHost?.ownerDocument.defaultView?.heldFetch?.followDelivery;
  const showDeliveryFailure=message=>showBackgroundActionFailure(message,undefined,{label});
  const showFailure=message=>{
   if(inPlace) showDeliveryFailure(message);
   else showNotice(message);
  };
  const clearPreview=inPlace ? previewStudioAction(item,studioActionPreviews[action],{parking:action==='later'}) : undefined;
  const companions=closes && inlineHost && view===tableView ? [inlineHost] : [];
  const hold=holdCard(item,hidden=>{if(hidden) view.applyAction();},{companions,hideDuringUndo:!inPlace});
  const resultItem=view===tableView ? item : rowIn(content,key);
  if(resultItem) tableView.startAction(resultItem);
  if(view!==tableView) view.startAction(item);
  let saved=false,refused=false;
  startListSave();
  showNotice('');
  const refuse=async reason=>{
   refused=true;
   const message='Not saved: '+reason;
   if(view===tableView){showFailure(message);return;}
   if(inPlace) showFailure(message);
   else view.showActionResult(item,undefined,'Item '+item.dataset.number,{kind:'failure',message});
   await refreshRefusedListOverlay(item,view);
  };
  await saveReviewAction(data,{
   url:reviewPagePath,form,hold,button,saveOnly:true,
   backgroundDelivery:{followDelivery:followDelivery && (delivery=>followDelivery(delivery,label)),
    deliveryFinished:result=>{if(result.send_failure) showDeliveryFailure(result.send_failure);}},
   sending:()=>setCardSubmitting(form,true),
   confirmedSave:result=>{
    saved=true;
    if(action==='later' || action==='answer') clearLaterRequest();
    confirmReviewDraft(draftKey,submittedDraft,confirmedReviewWords(data,result),form);
   },
   saved:()=>{},
   refused:code=>{if(action==='later' && code==='parking-deadline-passed') clearLaterRequest();},
   failed:refuse,unconfirmed:reason=>showFailure('Not saved: '+reason),deliveryFailed:showDeliveryFailure,
   undone:message=>{
    if(action==='later') clearLaterRequest();
    showNotice(message);form.elements.feedback.focus({preventScroll:true});
   },
   displayFailed:()=>showNotice('Saved; the item could not refresh.'),
   recover:async reason=>{
    if(view===tableView) await loadStudioQuestion(item,card,view);
    await refuse(reason);
   },
   finished:()=>{
    clearPreview?.();
    hold.restore();
    saving--;
    view.preserveRecordRowTop(()=>{
     if(saved && closes){
      view.closeCard(key,{focusShow:true});
      publishListItemClosed(view);
     }else if(form.isConnected){setCardSubmitting(form,false);form.syncSendLabels();}
     view.applyAction();
    });
    if(refused) restoreFocus?.();
    if(saved && action==='question') void loadStudioQuestion(item,card,view);
    refreshAfterListSave(saved);
   },
  });
 };
 bindReviewForm(form,{zone:()=>content.dataset.zone,settings:()=>JSON.parse(content.dataset.parking),send});
}
const listDetailRequests=new Map();
const listSignatures=new Map();
const usedListFeedbackRequests=new WeakSet();
// Order signature records by request start. Keep that order when a card is copied.
let listSignatureRevision=0;
function stampListSignatures(detail,revision){
 for(const source of detail.querySelectorAll('[data-list-signatures]'))
  source.dataset.listSignatureRevision=revision;
}
function readListSignatures(detail){
 const source=detail.querySelector('[data-list-signatures]');
 if(!source) return;
 const signed=JSON.parse(source.dataset.listSignatures);
 if(signed?.go && (signed.edit===null || signed.edit?.request && signed.edit.token) &&
    (signed.feedback===null || signed.feedback?.request && signed.feedback.token))
  return {...signed,revision:Number(source.dataset.listSignatureRevision ?? 0)};
}
async function readListActionResult(response,signatureRevision){
 const result=await response.json();
 if(result && (result.detail_html || result.waiting_details_html)) result.signatureRevision=signatureRevision;
 return result;
}
function listSignatureRowClosed(item,key){
 return item?.dataset.state==='Closed' || (!item || item!==activeListCard?.item) && closedKeys.has(key);
}
function rememberListSignatures(item,signed){
 if(!signed || signed.item!==item.dataset.itemId || signed.keeper+'/'+signed.id!==item.dataset.key) return;
 if(signed.edit && listSignatureRowClosed(item,item.dataset.key)) return;
 const current=listSignatures.get(signed.item);
 if(current && current.revision>=signed.revision) return current;
 listSignatures.set(signed.item,signed);
 return signed;
}
function listActionFields(item,kind){
 const signed=item?.[kind];
 if(!signed) throw new Error('The item edit data is unavailable.');
 return {keeper:item.keeper,id:item.id,request:freshListRequest(signed.request),token:signed.token};
}
function loadListSignatures(key,id){
 const overlay=activeListCard?.item;
 const item=overlay?.dataset.key===key ? overlay : rowIn(content,key);
 id ??= item?.dataset.itemId;
 if(item && item.dataset.itemId!==id) return Promise.reject(new Error('The item is unavailable.'));
 let signed=listSignatures.get(id);
 if(signed?.edit && listSignatureRowClosed(item,key)){
  listSignatures.delete(id);
  signed=undefined;
 }
 if(!signed || item && signed.keeper+'/'+signed.id!==item.dataset.key){
  if(!item) return Promise.reject(new Error('The item is unavailable.'));
  return readListDetail(item.dataset.key,item.dataset.listCardVersion)
   .then(result=>rememberListSignatures(item,result.signatures));
 }
 return signed;
}
async function listEditFields(key,id){
 return listActionFields(await loadListSignatures(key,id),'edit');
}
function readListDetail(key,version,readSince=0){
 const pending=listDetailRequests.get(key);
 if(pending) return pending.version===version && pending.startedAt>=readSince ? pending.result :
  pending.result.catch(()=>{}).then(()=>readListDetail(key,version,readSince));
 const query=new URLSearchParams({item:key,detail:'1'});
 const signatureRevision=++listSignatureRevision;
 const result=Promise.resolve().then(async()=>{
  const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  if(!response.ok) throw new Error('The item is unavailable.');
  const template=document.createElement('template');
  template.innerHTML=await response.text();
  const body=template.content.querySelector('[data-list-card-detail]');
  if(!body?.firstElementChild) throw new Error('The item is unavailable.');
  stampListSignatures(body,signatureRevision);
  return {text:body.innerHTML,revision:body.dataset.detailRevision ?? version,signatures:readListSignatures(body)};
 }).finally(()=>listDetailRequests.delete(key));
 listDetailRequests.set(key,{version,startedAt:performance.now(),result});
 return result;
}
async function readListSnapshotDetail(item,snapshot,{readSince,retainDetailOnError=false}={}){
 const key=snapshot.dataset.key;
 const keeperChanged=key!==item.dataset.key;
 try{
  const {text,revision,signatures}=await readListDetail(key,snapshot.dataset.listCardVersion,readSince);
  if(keeperChanged && (signatures?.item!==snapshot.dataset.itemId || signatures.keeper+'/'+signatures.id!==key))
   throw new Error('The item edit data is incomplete.');
  recordDetails(snapshot).innerHTML=text;
  snapshot.dataset.detailRevision=revision;
 }catch(error){
  if(keeperChanged || !retainDetailOnError) throw error;
 }
}
async function loadListDetail(item,view){
 const key=item.dataset.key,version=item.dataset.listCardVersion;
 const session=view.openSession;
 const loading=document.createElement('p');
 loading.dataset.listLoading='';
 loading.role='status';
 loading.textContent='Loading the item…';
 recordDetails(item).replaceChildren(loading);
 const current=()=>view.openItem===item && view.openSession===session && recordDetails(item).contains(loading);
 try{
  const {text,revision}=await readListDetail(key,version);
  if(!current()) return;
  if(item.dataset.listCardVersion!==version){void loadListDetail(item,view);return;}
  view.retainLoadedDetail?.(version,revision,text);
  view.preserveRecordRowTop(()=>view.presentItemRevision(item,revision,renderListDetail(revision,text,{view}),{initial:true}));
 }catch(_){
  if(current()){
   loading.className='record-row-status';
   showActionFailure(loading,'The item could not load. Close and open it to try again.');
  }
 }
}
function replaceListDetail(detail,text,{retainLinkedItems=true,signatureRevision}={}){
 const linked=retainLinkedItems ? detail.querySelector('[data-linked-items]') : null;
 const sequence=retainLinkedItems ? detail.querySelector('[data-sequence]') : null;
 const opened=openLinkedChanges(detail);
 detail.innerHTML=text;
 if(signatureRevision!==undefined) stampListSignatures(detail,signatureRevision);
 keepOpenLogs(detail);
 restoreLinkedChanges(detail,opened);
 if(linked && !detail.querySelector('[data-linked-items]')) detail.querySelector('.list-item-fields')?.after(linked);
 if(sequence && !detail.querySelector('[data-sequence]')){
  const place=detail.querySelector('[data-linked-items]');
  if(place) place.before(sequence); else detail.querySelector('.list-item-fields')?.after(sequence);
 }
}
function renderListDetail(revision,text,{retainLinks=false,signatureRevision,view=tableView}={}){
 return (row,detail)=>{
  const links=retainLinks ? detail.querySelector('[data-list-review-links]') : null;
  row.dataset.detailRevision=revision;
  replaceListDetail(detail,text,{retainLinkedItems:revision.startsWith('action:'),signatureRevision});
  if(links) detail.querySelector('[data-list-review-links]')?.replaceWith(links);
  installListDetail(row,view);
 };
}
function installSavedListDetail(request,revision,text,options,view=tableView){
 view.installOwnItemResult(request,revision,renderListDetail(revision,text,{...options,view}));
}
function presentListDetail(item,result,view=tableView){
 const revision=result.detail_revision,text=result.detail_html;
 if(revision && typeof text==='string')
  view.presentItemRevision(item,revision,renderListDetail(revision,text,{retainLinks:true,signatureRevision:result.signatureRevision,view}));
}
const tableView=createRecordTable({content:()=>content,
 shows,
 defaultShow:'all',
 keepHiddenShow:questionChipKept,
 normalizeWords,
 expandFilters:params=>{
  expandStateAlias(params,(show,state)=>{
   show=show || '';
   const aliases=Object.hasOwn(showAliases,show) ? showAliases[show] : showAliases['*'];
   const alias=Object.hasOwn(aliases,state) ? state : '';
   return Object.hasOwn(aliases,alias) ? aliases[alias] : show;
  });
  const [owner,showrunner]=ownerQueryKeys;
  if(params.has(showrunner)){
   params.set(owner,params.get(owner) || params.get(showrunner));
   params.delete(showrunner);
  }
 },
 filters:['producer','tag'],
 filtersSelected:({producer})=>{
  const selected=producer ? staffChipPrefix+producer : 'all';
  if(content.dataset.selectedProducer!==selected) content.dataset.selectedProducer=selected;
 },
 staffChipFilters:staffFilters,
 emptyFilters:(root,{filters})=>[
  ...activeChipLabels(root,'[data-filter-row] [aria-pressed="true"]:not([data-filter-value="all"])'),
  ...listTagSelection(filters.tag).map(tag=>'Tag: '+tag),
 ],
 firstFilter:root=>root.querySelector('[data-picker="owner"] [data-picker-open]'),
 closeHiddenItem:changingFilters=>changingFilters || !saving,
 ownsFocus:listOwnsFocus,
 keepItemOnMissingLink:true,
 rememberItem:item=>{
  resetTitleEditor(item.querySelector('[data-title-editor]'));
  if(!recordIsOpen(item)){
   unmountTitleControls(item);
   item.querySelector('[data-open-tag-editor]')?.remove();
  }
  recordDetails(item).querySelector('[data-feedback-form]')?.retainDraft?.();
 },
 itemRevision:item=>item.dataset.detailRevision,
 retainEmptyDetail:true,
 retainedDetailSlot:'[data-list-review-links]',
 detailInstalled:installListDetail,
 resolveStoredItem:key=>resolveListKey(content,key),
 hasKey:raw=>Boolean(rowIn(content,resolveListKey(content,raw))),
 pendingEntries:()=>closedPending,
 revealLinked:data=>linkRevealFields.some(([field,value])=>(data[field] || 'false')===value),
 missingItem:raw=>{
  const key=resolveListKey(content,raw);
  const number=key.match(/\/L([1-9]\d*)$/)?.[1];
  if(!number) return '';
  // A closed item opens when the Closed rows load.
  if(closedKeys.has(key)) return closedRowsFailed ? 'Item #'+number+' is closed' : '';
  return 'Item #'+number+' is not on the List';
 },
 applied:(_items,active,{rows,matches,count})=>{
  closedRowsSelection={active,matches,count};
  for(const row of rows) if(isQuestion(row.dataset)) showQuestionPill(row);
  showPendingUnparkCounts(rows,active,matches);
  showQuestionChips(active.type);
  queueMicrotask(loadClosedRowsWhenShown);
  releaseClosedQuestionUpdate();
  showListTagSelection(active,[...rows,...closedPending],matches);
  showFilterPills();
  mountTitleControls(tableView.openItem);
  mountOpenTagEditor(tableView.openItem);
  placeUndoNotices();
 },
 eligibleChip:(data,search,{filters})=>{
  if(search && !matchesWords(data,search)) return;
  const tags=listTagSelection(filters.tag);
  if(tags.length){
   const itemTags=data.tags ? JSON.parse(data.tags) : [];
   if(!tags.every(tag=>itemTags.includes(tag))) return;
  }
  if(closedHidden(data)) return;
  return data.studioActionChip || chipFor(data);
 },
 filterFacets,
 counts:(items,count,{counts,keys})=>
  count+' of '+(items.filter(item=>!closedHidden(item.dataset)).length+
   (keys.size ? 0 : closedPending.filter(entry=>!closedHidden(entry.dataset)).length))+' items shown · '+
   ((counts.show['needs-me'] ?? 0)+(counts.show.question ?? 0)+(counts.show.answered ?? 0))+' need you',
});
function listOwnsFocus(){
 if(parent===window || document.hasFocus()) return true;
 const frame=window.frameElement;
 return frame!==null && frame.ownerDocument.activeElement===frame;
}
function focusAfterQuestion(item){
 const rows=[...content.querySelectorAll('[data-list-item]')],index=rows.indexOf(item);
 const candidates=[...rows.slice(index+1),...rows.slice(0,index).reverse()];
 for(const row of candidates){
  const toggle=row.querySelector('.list-toggle');
  if(toggle?.getClientRects().length){
   toggle.focus();
   if(document.activeElement===toggle) return;
  }
 }
 content.querySelector('#list-search').focus();
}
let ownerNameWidth=0;
function sizeListColumns(){
 const table=content.querySelector('table');
 const numberWidth=table.querySelector('.list-number-column').getBoundingClientRect().width;
 if(!numberWidth) return;
 const tableWidth=table.getBoundingClientRect().width;
 const headingWidth=4.5*parseFloat(getComputedStyle(document.documentElement).fontSize);
 const ownerName=Math.max(headingWidth,ownerNameWidth+16);
 if(!matchMedia('(min-width:961px)').matches){
  content.style.setProperty('--list-owner-width',Math.min(ownerName,tableWidth*.24)+'px');
  return;
 }
 // Studio redesign: the Item column is the widest. Owner, State and Next step share the room
 // that the fixed columns leave, so Item stays the widest at each desktop width.
 const fixedWidth=['number','producer','eta','tags'].reduce((sum,name)=>
  sum+table.querySelector('.list-'+name+'-column').getBoundingClientRect().width,0);
 const ownerWidth=Math.min(ownerName,(tableWidth-fixedWidth)*.25);
 const room=tableWidth-fixedWidth-ownerWidth;
 content.style.setProperty('--list-owner-width',ownerWidth+'px');
 content.style.setProperty('--list-state-width',room*.24+'px');
 content.style.setProperty('--list-next-width',room*.36+'px');
}
addEventListener('resize',sizeListColumns);
function bindListControls(){
 for(const retry of content.querySelectorAll('[data-retry-list-read]'))
  retry.onclick=()=>void pageRefresh.refresh(true);
 content.querySelector('[data-retry-linked-read]')?.addEventListener('click',()=>void loadListCounts());
 bindListTags();
 bindFilterPickers();
 const ownerNames=content.querySelectorAll('.list-owner-name');
 ownerNameWidth=0;
 if(ownerNames.length){
  const measure=document.createElement('canvas').getContext('2d');
  if(measure){
   measure.font=getComputedStyle(ownerNames[0]).font;
   const names=new Set(Array.from(ownerNames,name=>name.textContent));
   for(const name of names) ownerNameWidth=Math.max(ownerNameWidth,measure.measureText(name).width);
   ownerNameWidth=Math.ceil(ownerNameWidth);
  }
 }
 sizeListColumns();
}
function listPickerSummary(zone){
 const format=new Intl.DateTimeFormat('en-US',{timeZone:zone,month:'short',day:'numeric',
  hour:'2-digit',minute:'2-digit',hourCycle:'h23',timeZoneName:'short'});
 return at=>{
  const parts=Object.fromEntries(format.formatToParts(at).map(part=>[part.type,part.value]));
  return parts.month+' '+parts.day+' '+parts.hour+':'+parts.minute+' '+parts.timeZoneName;
 };
}
const weekdays=['SU','MO','TU','WE','TH','FR','SA'];
const ordinalNames=['','first','second','third','fourth'];
const weekdayName=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',weekday:'long'});
const monthDayName=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',month:'long',day:'numeric'});
function scheduleDate(wall){
 const date=parseDateTimeDraft(wall)?.date;
 if(!date) return null;
 const day=date.getUTCDate(),weekday=weekdays[date.getUTCDay()];
 const last=new Date(date);last.setUTCDate(day+7);
 const ordinal=last.getUTCMonth()!==date.getUTCMonth() ? -1 : Math.ceil(day/7);
 return {date,day,weekday,ordinal,monthly:(ordinal===-1 ? 'last' : ordinalNames[ordinal])+' '+weekdayName.format(date)};
}
function repeatChoices(start){
 return {
  none:['Does not repeat',''],
  daily:['Daily','FREQ=DAILY'],
  weekly:['Weekly on '+weekdayName.format(start.date),'FREQ=WEEKLY;BYDAY='+start.weekday],
  monthly:['Monthly on the '+start.monthly,'FREQ=MONTHLY;BYDAY='+start.ordinal+start.weekday],
  yearly:['Annually on '+monthDayName.format(start.date),'FREQ=YEARLY'],
  weekdays:['Every weekday (Monday to Friday)','FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR'],
 };
}
function repeatParts(rule){
 return Object.fromEntries(rule.split(';').filter(Boolean).map(part=>part.split('=')));
}
function repeatEndEpoch(until){
 return Date.parse(until.replace(/(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z/,'$1-$2-$3T$4:$5:$6Z'));
}
function dateInZone(zone,epoch){
 const {year,month,day}=zoneParts(zone,epoch);
 return [year,month,day].map((value,index)=>String(value).padStart(index===0 ? 4 : 2,'0')).join('-');
}
function listScheduleDialog(template,parent){
 const dialog=document.getElementById(template).content.firstElementChild.cloneNode(true);
 parent.append(dialog);
 dialog.addEventListener('close',()=>dialog.remove(),{once:true});
 dialog.addEventListener('keydown',event=>{
  event.stopPropagation();
  if(event.key==='Enter' && event.target.matches('input')){
   event.preventDefault();dialog.querySelector('[data-done]').click();
  }
 });
 dialog.querySelector('[data-cancel]').onclick=()=>dialog.close();
 return dialog;
}
function customRepeat(parent,start,rule,zone){
 const dialog=listScheduleDialog('list-custom-repeat',parent);
 const field=name=>dialog.querySelector('[data-repeat-'+name+']');
 const parts=repeatParts(rule),frequency=field('frequency'),interval=field('interval');
 const days=[...field('week').querySelectorAll('button')],monthDay=field('month-day');
 const endDate=field('end-date'),count=field('count');
 const endRadio=value=>dialog.querySelector('[name=repeat-end][value="'+value+'"]');
 frequency.value=parts.FREQ ?? 'WEEKLY';interval.value=parts.INTERVAL ?? '1';
 const weeklyDays=parts.FREQ==='WEEKLY' && parts.BYDAY ? parts.BYDAY.split(',') : [start.weekday];
 for(const button of days) button.setAttribute('aria-pressed',String(weeklyDays.includes(button.dataset.weekday)));
 monthDay.options[0].textContent='Monthly on day '+start.day;
 monthDay.options[1].textContent='Monthly on the '+start.monthly;
 monthDay.value=parts.FREQ==='MONTHLY' && parts.BYDAY ? 'weekday' : 'date';
 const startDate=start.date.toISOString().slice(0,10);
 endDate.value=startDate;
 if(parts.UNTIL){
  endDate.value=dateInZone(zone,repeatEndEpoch(parts.UNTIL));
  endRadio('date').checked=true;
 }else if(parts.COUNT){
  count.value=parts.COUNT;endRadio('count').checked=true;
 }
 const end=()=>dialog.querySelector('[name=repeat-end]:checked').value;
 const done=dialog.querySelector('[data-done]'),changeStart=dialog.querySelector('[data-change-start]');
 const startStatus=dialog.querySelector('[data-repeat-start-status]');
 const selectedDays=()=>days.filter(button=>button.getAttribute('aria-pressed')==='true').map(button=>button.dataset.weekday);
 const showFields=()=>{
  field('week').hidden=frequency.value!=='WEEKLY';
  field('month').hidden=frequency.value!=='MONTHLY';
  endDate.disabled=end()!=='date';count.disabled=end()!=='count';
  const selected=selectedDays(),weekly=frequency.value==='WEEKLY';
  done.disabled=weekly && !selected.includes(start.weekday);
  changeStart.hidden=!done.disabled || !selected.length;
  startStatus.textContent=!weekly ? '' : !selected.length ? 'Select at least one repeat day.'
   : done.disabled ? 'The start date must fall on a selected repeat day.' : '';
 };
 for(const button of days) button.onclick=()=>{
  button.setAttribute('aria-pressed',String(button.getAttribute('aria-pressed')==='false'));
  showFields();
 };
 dialog.addEventListener('change',showFields);
 showFields();
 return new Promise(resolve=>{
  let result=null;
  dialog.addEventListener('close',()=>resolve(result),{once:true});
  const save=changeDate=>{
   const status=dialog.querySelector('[data-dialog-status]');
   const rule=['FREQ='+frequency.value];
   if(!interval.value || !interval.validity.valid || end()==='count' && (!count.value || !count.validity.valid)){
    status.textContent='Enter a positive whole number.';return;
   }
   if(interval.valueAsNumber!==1) rule.push('INTERVAL='+interval.valueAsNumber);
   if(frequency.value==='WEEKLY'){
    const order=[...weekdays.slice(1),weekdays[0]];
    const selected=selectedDays();
    rule.push('BYDAY='+order.filter(day=>selected.includes(day)).join(','));
   }
   if(frequency.value==='MONTHLY') rule.push(monthDay.value==='date' ? 'BYMONTHDAY='+start.day : 'BYDAY='+start.ordinal+start.weekday);
   if(end()==='count') rule.push('COUNT='+count.valueAsNumber);
   if(end()==='date'){
    if(!endDate.value || endDate.value<startDate){status.textContent='Choose an end date on or after the start.';return;}
    const date=new Date(endDate.value+'T00:00:00Z');
    const local=zoneEpoch(zone,date.getUTCFullYear(),date.getUTCMonth()+1,date.getUTCDate(),24*60)-1000;
    rule.push('UNTIL='+new Date(local).toISOString().replace(/[-:]|\.\d{3}/g,''));
   }
   result={rule:rule.join(';'),changeDate};
   dialog.close();
  };
  done.onclick=()=>save(false);
  changeStart.onclick=()=>save(true);
  dialog.showModal();
  const picker=parent.getBoundingClientRect(),box=dialog.getBoundingClientRect();
  if(innerWidth-picker.right>=box.width+32){
   dialog.dataset.besidePicker='';
   dialog.style.setProperty('--schedule-left',(picker.right+16)+'px');
   dialog.style.setProperty('--schedule-top',Math.max(16,Math.min(picker.top,innerHeight-box.height-16))+'px');
  }
 });
}
function chooseScheduleScope(parent,{number,canEditFollowing,removing,parking,changingRule}){
 const dialog=listScheduleDialog('list-repeat-scope',parent);
 if(removing) dialog.querySelector('h3').textContent='Close the repeated item';
 const thisRun=dialog.querySelector('[data-scope-this] input');
 const following=dialog.querySelector('[data-scope-following] input');
 const all=dialog.querySelector('[value=all]');
 thisRun.disabled=!number || parking || changingRule;
 following.disabled=following.closest('label').hidden=!canEditFollowing;
 dialog.querySelector('[data-scope-rule]').hidden=!changingRule;
 dialog.querySelector('[data-scope-park]').hidden=!parking;
 if(parking) dialog.querySelector('fieldset').setAttribute('aria-describedby','list-scope-park');
 [thisRun,following,all].find(choice=>!choice.disabled).checked=true;
 return new Promise(resolve=>{
  dialog.addEventListener('close',()=>resolve(dialog.returnValue || null),{once:true});
  dialog.querySelector('[data-done]').onclick=()=>dialog.close(dialog.querySelector('[name=scope-choice]:checked').value);
  dialog.showModal();
 });
}
function fitSchedulePicker(menu){
 const {top,right}=menu.parentElement.getBoundingClientRect();
 const width=document.documentElement.clientWidth;
 const {offsetWidth:pickerWidth,offsetHeight:pickerHeight}=menu;
 const baseLeft=right-pickerWidth,baseTop=top-pickerHeight-6;
 const left=Math.max(16,Math.min(baseLeft,width-pickerWidth-16));
 const pickerTop=Math.max(16,Math.min(baseTop,innerHeight-pickerHeight-16));
 menu.style.setProperty('--list-picker-x',left-baseLeft+'px');
 menu.style.setProperty('--list-picker-y',pickerTop-baseTop+'px');
}
function fitOpenSchedulePicker(){
 const menu=recordDetails(tableView.openItem)?.querySelector('[data-later-menu]:not([hidden])');
 if(menu?.offsetWidth) fitSchedulePicker(menu);
}
addEventListener('scroll',fitOpenSchedulePicker,{passive:true});
addEventListener('resize',fitOpenSchedulePicker);
const openParkMenus=new Set();
const parkOverflowRemoval=new MutationObserver(syncParkOverflow);
let parkOverflowContainers=new Set();
function syncParkOverflow(){
 const next=new Set();
 const include=control=>{
  const wrapper=control.closest('.list-table');
  if(!wrapper) return;
  next.add(wrapper);
  const rows=control.closest('tbody');
  if(rows && wrapper.contains(rows)) next.add(rows);
 };
 for(const menu of openParkMenus){
  if(menu.isConnected && !menu.hidden) include(menu);
  else openParkMenus.delete(menu);
 }
 const focus=document.activeElement;
 if(focus?.matches('.list-eta:focus-visible')) include(focus);
 for(const container of parkOverflowContainers) if(!next.has(container)) container.removeAttribute('data-park-overflow');
 for(const container of next) if(!parkOverflowContainers.has(container)) container.setAttribute('data-park-overflow','');
 if(next.size && !parkOverflowContainers.size) parkOverflowRemoval.observe(document.body,{childList:true,subtree:true});
 if(!next.size) parkOverflowRemoval.disconnect();
 parkOverflowContainers=next;
}
for(const event of ['focusin','focusout','keydown','pointerdown']) document.addEventListener(event,event=>{
 if(event.target instanceof Element && event.target.matches('.list-eta')) queueMicrotask(syncParkOverflow);
},true);
function trackParkMenu(menu,onClose=()=>{}){
 const fitPicker=()=>{
  if(!menu.offsetWidth){pickerSize.disconnect();return;}
  fitSchedulePicker(menu);
 };
 const pickerSize=new ResizeObserver(fitPicker);
 const observer=new MutationObserver(()=>{
  if(!menu.hidden) openParkMenus.add(menu);
  syncParkOverflow();
  if(menu.hidden){onClose();pickerSize.disconnect();}
  else{
   fitPicker();
   pickerSize.observe(menu.closest('.list-actions'));
   pickerSize.observe(menu.parentElement);
   pickerSize.observe(menu);
  }
 });
 observer.observe(menu,{attributes:true,attributeFilter:['hidden']});
}
function bindScheduleFields(form,until,zone,draft,edit,onParkClose){
 const panel=form.querySelector('[data-schedule-template]').content.firstElementChild.cloneNode(true);
 const words=panel.querySelector('[data-schedule-words]'),select=panel.querySelector('[data-repeat]');
 const menu=form.querySelector('[data-later-menu]'),status=panel.querySelector('[data-schedule-status]');
 const picker=menu.querySelector('[data-later-custom]'),save=picker.querySelector('.later-save');
 const calendar=document.createElement('div');
 calendar.append(...[...picker.children].filter(child=>child!==save));
 picker.prepend(calendar);
 trackParkMenu(menu,()=>{panel.remove();onParkClose?.();});
 const custom=panel.querySelector('[data-edit-custom]');
 const label=panel.querySelector('[data-repeat-field]');
 const {start='',rule='',repeatStart,repeatText,repeatZone,repeatOffset,revision}=panel.dataset;
 const number=Number(panel.dataset.run || 0);
 const savedWords=words.value;
 const currentDraft=draft?.revision===revision && draft.number===number ? draft : undefined;
 until.value=currentDraft?.until ?? start;
 words.value=currentDraft?.words ?? savedWords;
 let pickerUntil=until.value,editedUntil=currentDraft?.until;
 const draftUntil=()=>until.value===pickerUntil ? editedUntil : until.value;
 const startChanged=()=>!start || (draftUntil()!==undefined && start!==until.value);
 const initialDay=scheduleDate(start)?.date.getTime();
 const savedChoices=repeatStart ? repeatChoices(scheduleDate(repeatStart)) : {};
 const savedPreset=Object.keys(savedChoices).find(key=>savedChoices[key][1]===rule);
 let choice=currentDraft?.repeat?.choice ?? (savedPreset || (rule==='FREQ=WEEKLY' ? 'weekly' : rule ? 'custom' : 'none'));
 let customRule=currentDraft?.repeat?.rule ?? rule;
 let repeatEdited=Boolean(currentDraft?.repeat);
 const preset=(at,value)=>repeatChoices(at)[value]?.[1];
 const datePreset=()=>['weekly','monthly','yearly'].includes(choice);
 const savedOption=new Option(repeatText,'saved');
 savedOption.disabled=true;
 const customOption=select.querySelector('[value=custom]');
 function repeatChange(at){
  if(!at) return undefined;
  const candidate=choice==='custom' ? customRule : preset(at,choice);
  const dateRuleChanged=datePreset() && repeatChoices(at)[choice][0]!==repeatText;
  if(repeatEdited){
   if(candidate!==rule || (rule && repeatZone!==zone) || dateRuleChanged) return candidate;
  }else if(dateRuleChanged && startChanged() && at.date.getTime()!==initialDay){
   return candidate;
  }
 }
 function repeatStartError(repeat,changedStart){
  if(!changedStart && repeat===undefined) return '';
  const nextRule=repeatParts(repeat ?? rule);
  if(!nextRule.BYDAY && !nextRule.BYMONTHDAY && !nextRule.UNTIL) return '';
  const epoch=dateTimeDraftEpoch(zone,changedStart ? until.value : start);
  if(!Number.isFinite(epoch)) return '';
  if(nextRule.UNTIL && epoch>repeatEndEpoch(nextRule.UNTIL))
   return 'Choose an end date on or after the start.';
  const day=repeat!==undefined ? dateInZone(zone,epoch)
   : repeatZone ? dateInZone(repeatZone,epoch)
   : new Date(epoch+Number(repeatOffset)*1000).toISOString().slice(0,10);
  const at=scheduleDate(day+'T00:00');
  if(nextRule.FREQ==='WEEKLY' && nextRule.BYDAY && !nextRule.BYDAY.split(',').includes(at.weekday))
   return 'The start date must fall on a selected repeat day.';
  if(nextRule.FREQ==='MONTHLY'){
   const ordinal=nextRule.BYDAY?.startsWith('-') ? at.ordinal : Math.ceil(at.day/7);
   if((nextRule.BYMONTHDAY && Number(nextRule.BYMONTHDAY)!==at.day) ||
      (nextRule.BYDAY && nextRule.BYDAY!==ordinal+at.weekday))
    return 'The start date must match the monthly repeat day.';
  }
  return '';
 }
 function update(){
  const at=scheduleDate(until.value);
  select.hidden=label.hidden=!words.value.trim() || !at;
  custom.hidden=select.hidden || choice!=='custom';
  const repeat=repeatChange(at);
  status.textContent=select.hidden ? '' : repeatStartError(repeat,startChanged());
  if(!at) return;
  const choices=repeatChoices(at);
  for(const [value,[label]] of Object.entries(choices)) select.querySelector('[value='+value+']').textContent=label;
  customOption.textContent=choice==='custom' && rule && customRule===rule ? 'Custom · '+repeatText : 'Custom…';
  const showSaved=datePreset() && repeat===undefined && choices[choice][0]!==repeatText;
  if(showSaved) select.prepend(savedOption);
  else savedOption.remove();
  select.value=showSaved ? 'saved' : choice;
  select.querySelector('[value=weekdays]').disabled=['SU','SA'].includes(at.weekday) && choice!=='weekdays';
 }
 update();
 words.addEventListener('input',()=>{
  update();edit();
  const summary=menu.querySelector('[data-later-summary]');
  summary.textContent=summary.textContent.replace(/^(Starts|Parks until) /,words.value.trim() ? 'Starts ' : 'Parks until ');
 });
 until.addEventListener('input',event=>{
  if(event.detail?.edited!==false && until.value!==pickerUntil) editedUntil=until.value;
  pickerUntil=until.value;
  update();
 });
 const openCustom=async()=>{
  const at=scheduleDate(until.value);
  const saved=await customRepeat(menu,at,choice==='custom' ? customRule : preset(at,choice),zone);
  if(saved){choice='custom';customRule=saved.rule;repeatEdited=true;edit();}
  update();
  if(saved?.changeDate) calendar.querySelector('[tabindex="0"]').focus();
  else select.focus({preventScroll:true});
 };
 custom.addEventListener('click',openCustom);
 select.addEventListener('change',()=>{
  status.textContent='';
  if(select.value==='custom') void openCustom();
  else{choice=select.value;repeatEdited=true;update();edit();}
 });
 return {
  attach:()=>save.before(panel),
  draft:()=>{
   const date=draftUntil();
   const changes={};
   if(date!==undefined && date!==start) changes.until=date;
   if(words.value!==savedWords) changes.words=words.value;
   if(repeatEdited) changes.repeat={choice,rule:customRule};
   if(Object.keys(changes).length) return {revision,number,...changes};
  },
  retainDate:()=>{pickerUntil=editedUntil=until.value;},
  data:(action)=>{
   const repeat=action==='schedule' ? repeatChange(scheduleDate(until.value)) : undefined;
   return {number,revision,scope:'',repeat,words:words.value.trim(),startChanged:startChanged()};
  },
  applySeriesRepeat:data=>{
   if(data.scope==='this'){
    data.repeat=undefined;
    return true;
   }
   status.textContent=repeatStartError(data.repeat,data.startChanged);
   return !status.textContent;
  },
  scheduled:!!(start || rule),
  repeating:!!rule,
  words:()=>words.value.trim(),
  scope:(action,data)=>chooseScheduleScope(menu.hidden ? form : menu,
   {number,canEditFollowing:panel.hasAttribute('data-following'),removing:action==='remove',
    parking:action==='park' || action==='park-until-delivered',
    changingRule:action==='schedule' && repeatEdited && data.repeat!==undefined}),
  showError:message=>{status.textContent=message;},
 };
}
function bindFeedbackForm(form,view=tableView){
  let item=recordFromDetail(form);
  const key=item.dataset.key;
  const notice=form.querySelector('[data-send-status]');
  const unpark=form.querySelector('[value="unpark"]'),parkedDetail=form.querySelector('[data-parked-detail]');
  showActionFailure(notice,view.actionNotice(item));
  showListReadFailure(notice,linkedReviewDrafts.get(key));
  const waitingForm=form.hasAttribute('data-waiting-actions');
  const zone=content.dataset.zone;
  const confirmation=()=>({state:item.dataset.state,marks:item.dataset.marks,parked:item.dataset.parked,askedAfterPark:item.dataset.askedAfterPark,
   unread:item.dataset.unread==='true',unreadDelivery:item.dataset.unreadDelivery,unreadAnswer:item.dataset.unreadAnswer,
   unreadSort:JSON.parse(item.dataset.sortValues)[7]});
  let confirmed=confirmation();
  const syncConfirmed=(metadataOnly=false)=>{
   item.dataset.state=confirmed.state;
   if(confirmed.marks!==undefined) item.dataset.marks=confirmed.marks;
   item.dataset.parked=confirmed.parked;
   if(confirmed.askedAfterPark!==undefined) item.dataset.askedAfterPark=confirmed.askedAfterPark;
   item.dataset.unreadDelivery=confirmed.unreadDelivery;
   item.dataset.unreadAnswer=confirmed.unreadAnswer;
   if(!metadataOnly && unpark) unpark.hidden=confirmed.state!=='Scheduled' && (!isParked(confirmed) || confirmed.state==='Closed');
   syncUnread(item,metadataOnly ? null : form,confirmed.unread,confirmed.unreadSort);
  };
  const applySavedState=(result,{keepDetailFocus=false,hasDetail=false,metadataOnly=false}={})=>{
   delete item.dataset.listReviewVersion;
   if(typeof result.review_summary_html==='string'){
    const summary=item.querySelector('[data-list-review-summary]');
    if(summary) summary.innerHTML=result.review_summary_html;
   }
   if(typeof result.change_answer_time==='number'){
    item.dataset.changeAnswerTime=String(result.change_answer_time);
    item.dataset.unreadChange=String(result.change_answer_time>0);
   }
   if(typeof result.item_state==='string') confirmed.state=result.item_state;
   if(typeof result.item_marks==='string') confirmed.marks=result.item_marks;
   if(confirmed.state==='Closed'){
    closedKeys.add(key);
    if(listSignatures.get(item.dataset.itemId)?.edit) listSignatures.delete(item.dataset.itemId);
    if(!metadataOnly) view.closeCard(key);
   }
   const unread=result.unread==='true';
   if(['true','false'].includes(result.parked))
    confirmed.parked=result.parked_until===deliveryParking ? deliveryParking : result.parked;
   if(['true','false'].includes(result.unread_delivery)) confirmed.unreadDelivery=result.unread_delivery;
   if(['true','false'].includes(result.unread_answer)) confirmed.unreadAnswer=result.unread_answer;
   if(['true','false'].includes(result.unread)){
    confirmed.unread=unread;
    confirmed.unreadSort=unread ? (result.unread_sort ?? confirmed.unreadSort) : 0;
   }
   syncConfirmed(metadataOnly);
   const state=showListState(item,confirmed.state,confirmed.marks);
   const stamp=item.querySelector('[data-list-state-time]');
   if(stamp && typeof result.state_time_html==='string') stamp.innerHTML=result.state_time_html;
   const sortValues=JSON.parse(item.dataset.sortValues);
   let scheduledNote=item.querySelector('[data-scheduled-note]');
   if(typeof result.scheduled_note==='string'){
    if(!scheduledNote){scheduledNote=document.createElement('small');scheduledNote.dataset.scheduledNote='';state.after(scheduledNote);}
    scheduledNote.textContent=result.scheduled_note;
   }else if(confirmed.state!=='Scheduled') scheduledNote?.remove();
   if(Array.isArray(result.eta_sort)){
    const eta=item.querySelector('.list-eta');
    eta.title=result.eta_full;
    eta.querySelector('.list-eta-full').textContent=result.eta_full;
    showEtaLines(eta.querySelector('.list-eta-text'),result.eta_short);
    eta.classList.toggle('warning',!result.scheduled_note && confirmed.state!=='Closed' &&
     result.eta_sort[0]===0 && result.eta_sort[1]*1000<Date.now());
    sortValues[6]=result.eta_sort;
   }
   if(typeof result.next_step_html==='string'){
    item.querySelector('[data-label="Next step"]').innerHTML=result.next_step_html;
    sortValues[5]=result.next_step_sort;
   }
   item.dataset.sortValues=JSON.stringify(sortValues);
   if(typeof result.parked_until==='string'){
    let note=item.querySelector('[data-parked-note]');
    const text=result.parked_until ? 'Parked until '+result.parked_until : '';
    if(!metadataOnly && parkedDetail){
     parkedDetail.textContent=result.scheduled_note ?? text;
     parkedDetail.hidden=!parkedDetail.textContent;
    }
    if(result.parked_until){
     if(!note){note=document.createElement('small');note.dataset.parkedNote='';state.parentElement.append(note);}
     note.textContent=text;
    }else note?.remove();
   }
   if(['true','false'].includes(result.open_question)) item.dataset.openQuestion=result.open_question;
   if(['true','false'].includes(result.open_followup)) item.dataset.openFollowup=result.open_followup;
   if(['true','false'].includes(result.asked_after_park)) item.dataset.askedAfterPark=result.asked_after_park;
   if(['true','false'].includes(result.open_ask)) item.dataset.openAsk=result.open_ask;
   const questionNote=item.querySelector('[data-open-question-note]');
   if(item.dataset.openQuestion==='true'){
    if(!questionNote){
     const lastMark=Array.from(state.parentElement.querySelectorAll('[data-item-mark]')).at(-1);
     (lastMark ?? state).after(content.querySelector('[data-producer-answering-template]').content.cloneNode(true));
    }
   }else questionNote?.remove();
   if(typeof result.check_html==='string'){
    const check=item.querySelector('[data-list-check]');
    if(check) check.outerHTML=result.check_html;
    else if(result.check_html)
     (item.querySelector('[data-open-question-note]') ?? state).insertAdjacentHTML('afterend',result.check_html);
   }
   const waiting=result.waiting_for_answer==='true';
   if(typeof result.waiting_for_answer==='string') item.dataset.waitingForAnswer=result.waiting_for_answer;
   if(waiting && !hasDetail && !metadataOnly && confirmed.state!=='Closed'){
    const detail=recordDetails(item);
    if(typeof result.waiting_details_html==='string'){
     const field=keepDetailFocus && listOwnsFocus() && detail.contains(document.activeElement)
      ? document.activeElement : null;
     const reviewLink=field?.matches('[data-list-review-card]') ? reviewLinkPlace(field) : null;
     view.updateItemDetail(item,detail=>{
      replaceListDetail(detail,result.waiting_details_html,{signatureRevision:result.signatureRevision});
      rememberListSignatures(item,readListSignatures(detail));
     });
     if(reviewLink) restoreReviewLink(reviewLink);
     else if(field?.id && field!==unpark) document.getElementById(field.id)?.focus({preventScroll:true});
     return detail.querySelector('[data-feedback-form]');
    }
    const note=detail.querySelector('[data-waiting-note]');
    note.hidden=false;
   }
  };
  const words=form.elements.words,until=form.elements.until;
  const tell=form.querySelector('[value="tell"]'),ask=form.querySelector('[value="question"]');
  const notFixed=form.querySelector('[value="not works"]');
  const repairReceiver=sendReceiver(notFixed);
  const works=form.querySelector('[value="works"]'),repairActions=form.querySelector('.list-repair-actions');
  const syncTell=()=>{
   const closed=closedKeys.has(key);
   if(view===tableView && studioQuestionUpdateIsPending(item)){
    const read=form.querySelector('[value="read"]');
    if(read) read.disabled=true;
   }
   const repaired=item.dataset.state==='Delivered';
   const retryRepair=repairRequests.get(key);
   const canReject=Boolean(!closed && notFixed && (repaired || retryRepair));
   if(repairActions) repairActions.hidden=!canReject;
   if(works){
    const hidden=!repaired || Boolean(retryRepair);
    if(works.hidden!==hidden){
     works.hidden=hidden;
     syncSuggestedAction(item,form);
    }
   }
   if(notFixed){
    const name=retryRepair?.payload.receiver ?? repairReceiver;
    if(name) notFixed.dataset.sendReceiver=name;
    updateSendLabel(notFixed);
    notFixed.disabled=!canReject || Boolean(form.dataset.sending) || repairRequests.sending(key);
   }
   if(!tell){
    if(ask) ask.disabled=Boolean(form.dataset.sending) || !words.value.trim();
    return;
   }
   const retry=matching('tell');
   const name=retry?.receiver ?? recipients.receiver;
   const askRetry=matching('question','');
   const askReceiver=askRetry ? askRetry.askReceiver : recipients.askReceiver;
   const split=recipients.showAskName && askReceiver && askReceiver!==name;
   const wordsLabel=canReject ? 'Your words about this repair' :
    split ? 'Your words' : 'Your words for '+name+' about this item';
   tell.textContent=retry?.tellLabel ?? recipients.tellLabel;
   tell.dataset.sendReceiver=name;
   words.placeholder=wordsLabel;
   words.setAttribute('aria-label',wordsLabel);
   tell.disabled=closed || Boolean(form.dataset.sending) || !words.value.trim();
   if(ask){
    ask.textContent=split ? 'Ask '+askReceiver : 'Ask question';
    if(askReceiver==null) ask.removeAttribute('data-send-receiver');
    else ask.dataset.sendReceiver=askReceiver;
    updateSendLabel(ask);
    ask.disabled=tell.disabled;
   }
  };
  const recipients={receiver:sendReceiver(tell),
   tellLabel:tell?.textContent,askReceiver:sendReceiver(ask),
   showAskName:form.hasAttribute('data-studio-question')};
  const newRequest=()=>{
   const {keeper,id,feedback}=listSignatures.get(item.dataset.itemId);
   const {request,token,change_read:changeRead}=feedback;
   const attempt=usedListFeedbackRequests.has(feedback) ? freshListRequest(request) : request;
   usedListFeedbackRequests.add(feedback);
   return {keeper,id,request:attempt,token,changeRead,...recipients};
  };
  const draft=drafts.get(key);if(draft) words.value=draft.words;
  let draftStamp=draft?.stamp ?? 0;
  const unconfirmed=draft?.unconfirmed ?? new Set();
  const parkSettings=()=>JSON.parse(content.dataset.parking);
  const edit=()=>{
   draftStamp=Math.max(draftStamp,drafts.get(key)?.stamp ?? 0)+1;
   retain();persistDraft();
  };
  const onParkClose=view===tableView ? undefined : refreshAfterOverlayPark;
  const scheduleEditor=form.querySelector('[data-schedule-template]')
   ? bindScheduleFields(form,until,zone,draft?.schedule,edit,onParkClose) : null;
  const matching=(action,scheduleKey)=>[...unconfirmed].findLast(attempt=>attempt.words===words.value &&
   (attempt.action==='park-until-delivered' || attempt.until===until.value) &&
   (scheduleKey===undefined || attempt.scheduleKey===scheduleKey) &&
   (action===undefined || attempt.action===action));
  async function saveTopDuringSend(button){
   const signed=listSignatures.get(item.dataset.itemId);
   if(!signed?.feedback) return;
   const data=new URLSearchParams({...listActionFields(signed,'feedback'),action:'top',words:'',until:''});
   const restoreFocus=!inlineHost ? studioActionFocus(view,form,button) : undefined;
   startListSave();
   const priority=beginPrioritySave(item,'top');
   let saved=false,refused=false;
   try{
    const options={method:'POST',body:data,requestTimeoutSeconds:listRequestSeconds()};
    const response=await (!inlineHost
     ? postBackgroundAction(holdCard(item,undefined,{hideDuringUndo:false}),actionPath,options,null,
      {undoLabel:'Item '+item.dataset.number})
     : fetch(actionPath,{...options,signal:listRequestSignal()}));
    const result=await response.json();
    refused=response.headers?.get('X-Send-Hold')==='refused' || (response.status>=400 && response.status<500);
    if(!response.ok || result.state!=='saved') throw new Error(result.reason || 'The server has not confirmed the priority save.');
    saved=true;
    priority.confirm(result);
   }catch(error){
    if(!(error instanceof SendUndone)){
     if(inlineHost) showActionFailure(notice,error.message);
     else showBackgroundActionFailure(error.message,undefined,{label:listItemLabel(item)});
    }
   }finally{
    priority.finish(saved);saving--;
    if(refused) restoreFocus?.();
    refreshAfterListSave(true);
   }
  }
  let retiredDraft=false;
  const retainDraft=()=>{
   const latest=drafts.get(key);
   if(retiredDraft || latest?.stamp>draftStamp) return;
   drafts.set(key,{words:waitingForm ? latest?.words ?? '' : words.value,
    stamp:draftStamp,unconfirmed,schedule:waitingForm ? latest?.schedule : scheduleEditor?.draft()});
  };
  const retain=()=>{retainDraft();syncTell();};
  form.retainDraft=retainDraft;
  bindActionWordsRetries(item,form);
  form.syncRepair=syncTell;
  form.applySavedState=applySavedState;
  if((closedKeys.has(key) && item.dataset.questionItem===undefined) || clearsAwaitingSnapshot.has(key)) setCardSubmitting(form,true);
  syncPriorityButton(item,form);
  retain();
  const persistDraft=()=>{
   try{repairRequests.rememberDraft(key,drafts.get(key));}
   catch(error){showActionFailure(notice,error.message);}
  };
  form.clearSentWords=(stamp,sent)=>{
   if(draftStamp!==stamp || words.value!==sent) return;
   words.value='';syncTell();
  };
  const clearSentDraftFields=(stamp,sent)=>{
   form.clearSentWords(stamp,sent);
   for(const row of new Set([item,view.openItem,tableView.openItem,activeListCard?.item])){
    if(row?.dataset.key!==key) continue;
    const detail=recordDetails(row);
    const current=detail?.querySelector('[data-feedback-form]');
    if(current!==form) current?.clearSentWords?.(stamp,sent);
    detail?.querySelector('[data-review-draft]')?.closest('label')?.remove();
   }
  };
  const clearSavedDraft=(stamp,sent)=>{
   const latest=drafts.get(key);
   if(latest?.stamp!==stamp || latest.words!==sent) return;
   drafts.set(key,{...latest,words:''});
   clearSentDraftFields(stamp,sent);
   persistDraft();
  };
  words.addEventListener('input',edit);until.addEventListener('input',edit);
  const parkToggle=form.querySelector('[data-later-toggle]');
  const formatParkingTime=listPickerSummary(zone);
  if(scheduleEditor) bindDateTimePicker(form,{zone,settings:parkSettings,summaryPrefix:'',
   prepareMenu:scheduleEditor.attach,openCustom:scheduleEditor.scheduled,
   formatSummary:at=>(scheduleEditor.words() ? 'Starts ' : 'Parks until ')+formatParkingTime(at),
   retryTime:()=>Date.parse((scheduleEditor.words() ?
    [...unconfirmed].findLast(attempt=>attempt.action==='schedule' && attempt.until===until.value &&
      JSON.parse(attempt.scheduleKey).words===scheduleEditor.words()) : matching('park'))?.parkingTime ?? '')});
  else if(parkToggle){
   trackParkMenu(form.querySelector('[data-later-menu]'),onParkClose);
   bindDateTimePicker(form,{zone,settings:parkSettings,summaryPrefix:'Parks until ',
    formatSummary:formatParkingTime,retryTime:()=>Date.parse(matching('park')?.parkingTime ?? '')});
  }
  const submit=async (submitter,restorePriorFocus)=>{
   const current=recordFromDetail(form);
   const formKey=current?.dataset.key;
   const closedRead=closedKeys.has(key) && submitter?.value==='read' && current?.dataset.questionItem!==undefined;
   if((closedKeys.has(key) && !closedRead) || clearsAwaitingSnapshot.has(key) ||
    !view.canSubmit(form,formKey) || current!==view.openItem || !form.isConnected || view.rowFading(key)) return;
   const buttonAction=submitter?.value || 'tell';
   if(buttonAction==='top' || buttonAction==='clear-top'){
    if(submitter.disabled || closingListForms.has(form) || prioritySaves.has(current.dataset.producer)) return;
    if(buttonAction==='top' && form.dataset.sending){void saveTopDuringSend(submitter);return;}
   }
   if(cardSubmitBlocked(form)) return;
   if(item!==current){item=current;confirmed=confirmation();}
   const parkForDelivery=buttonAction==='park-until-delivered',preset=Boolean(submitter?.dataset.laterPreset);
   const parks=buttonAction==='park' || parkForDelivery || preset;
   const action=buttonAction==='park' && scheduleEditor?.words() ? 'schedule'
    : buttonAction==='unpark' && scheduleEditor?.scheduled ? 'unschedule' : preset ? 'park' : buttonAction;
   const restoreFocus=inlineHost ? undefined : restorePriorFocus ?? studioActionFocus(view,form,submitter);
   const questionRead=action==='read' && current.dataset.questionItem!==undefined;
   const closesItem=action==='remove' ||
    (questionRead && current.dataset.questionItem===questionFromNate && current.dataset.state==='Answered');
   const saveAttempt=questionRead ? newSaveAttempt() : '';
   if(questionRead && view===tableView && studioQuestionUpdateIsPending(current)) return;
   if(action==='question' && view===tableView && studioQuestionUpdateIsPending(current)){
    if(!words.value.trim()) return;
    showStudioQuestionUpdate(current);
    const nextForm=recordDetails(current).querySelector('[data-question-read]');
    if(nextForm!==form) nextForm?.submitFollowupAfterUpdate(restoreFocus);
    return;
   }
   const scheduleWrite=['schedule','unschedule','start-now'].includes(action);
   const parkingReceipt=parks || scheduleWrite;
   const changesParking=parks || action==='unpark' || scheduleWrite;
   const closeSavedCard=()=>{
    view.closeCard(key,{focusShow:parkForDelivery});
    publishListItemClosed(view);
   };
   const focusUnpark=buttonAction==='unpark' && document.activeElement===unpark;
   const rejectsRepair=action==='not works';
   const dismissInline=inlineHost && view===tableView &&
    (parks || scheduleWrite || action==='works' || action==='remove' || action==='read' || rejectsRepair);
   const usesWords=action==='tell' || action==='question' || rejectsRepair;
   const saveAction=changesParking || action==='read' || action==='remove' || action==='works';
   const readReceiver=questionRead && words.value.trim() ? form.dataset.readReceiver : null;
   const receiver=readReceiver ?? sendReceiver(submitter ?? tell);
   const changesPriority=action==='top' || action==='clear-top';
   const heldSave=(saveAction || !inlineHost && changesPriority) && content.dataset.undoEnabled==='true';
   const asksQuestion=action==='question';
   if(rejectsRepair && repairRequests.sending(key)) return;
   const submittedWords=rejectsRepair ? normalizeRepairWords(words.value) : words.value.trim();
   if((action==='tell' || asksQuestion) && !submittedWords) return;
   if(parkForDelivery && scheduleEditor?.words()){
    scheduleEditor.showError('Clear the instruction to park until delivery.');return;
   }
   const schedule=scheduleEditor?.data(action);
   if(scheduleEditor?.repeating && (changesParking || action==='remove')){
    schedule.scope=action==='start-now' ? 'this' : await scheduleEditor.scope(action,schedule);
    if(!schedule.scope || closedKeys.has(key) || !view.canSubmit(form,formKey) || !form.isConnected) return;
   }
   if(action==='schedule' && !scheduleEditor.applySeriesRepeat(schedule)) return;
   const scopedRemove=action==='remove' && Boolean(schedule?.scope);
   const closeInBackground=action==='remove' && schedule?.scope!=='this';
   const inPlace=closeInBackground || action==='unpark' ||
    !inlineHost && (Object.hasOwn(studioActionPreviews,action) || changesPriority);
   const backgroundSave=inPlace && !rejectsRepair;
   const itemLabel='Item '+item.dataset.number;
   const deliveryLabel=listItemLabel(item);
   const failureLabel=inPlace || action==='remove' ? deliveryLabel : itemLabel;
   const showSaveFailure=message=>showBackgroundActionFailure(message,undefined,{label:failureLabel});
   const showDeliveryFailure=message=>showBackgroundActionFailure(message,undefined,{label:deliveryLabel});
   const followCloseDelivery=inlineHost?.ownerDocument.defaultView?.heldFetch?.followDelivery;
   const scheduleKey=scheduleWrite || schedule?.scope ? JSON.stringify(schedule) : '';
   const clearsPriority=action==='clear-top';
   const retry=changesPriority || (preset && !parkForDelivery) ? undefined : matching(action,scheduleKey);
   let parkingTime=parkForDelivery ? deliveryParking : retry?.parkingTime ?? until.value;
   if(action==='schedule' && !schedule.startChanged) parkingTime='';
   else if(action==='park' && !parkForDelivery && !retry && (preset || !/^\d{4}-\d{2}-\d{2}$/.test(parkingTime))){
    parkingTime=parkRequestTime(form,submitter,zone,parkSettings(),until.value);
    if(!parkingTime){showActionFailure(notice,'Choose a future parking time.');return;}
   }else if(action==='schedule'){
    if(!retry && (action==='schedule' || !/^\d{4}-\d{2}-\d{2}$/.test(parkingTime))){
     const at=dateTimeDraftEpoch(zone,parkingTime);
     if(!(at>Date.now())){showActionFailure(notice,'Choose a future start time.');return;}
     parkingTime=new Date(at).toISOString();
    }
   }
   if(changesParking) closeDateTimePicker(form.querySelector('[data-later-menu]'),false);
   if(!retry && !listSignatures.get(current.dataset.itemId)?.feedback) return;
   const attempt=retry ?? {...newRequest(),action,words:words.value,until:until.value,parkingTime,scheduleKey};
   const {keeper,id,request:signedRequest,token}=attempt;
   const data=new URLSearchParams({keeper,id,request:signedRequest,token,action:parkForDelivery ? 'park' : action,
    words:words.value,until:until.value});
   if(action==='read' && attempt.changeRead) data.set('change_read',attempt.changeRead);
   if(parks || scheduleWrite) data.set('until',parks ? parkingTime : '');
   if(action==='schedule' || clearsPriority) data.set('words','');
   if(schedule?.scope){data.set('scope',schedule.scope);data.set('run',schedule.number);}
   if(scheduleWrite || schedule?.scope) data.set('schedule_revision',schedule.revision);
   if(action==='schedule'){
    data.set('schedule_words',schedule.words);
    if(schedule.repeat!==undefined) data.set('repeat',schedule.repeat);
   }
   let repair;
   if(rejectsRepair){
    data.set('words',submittedWords);
    retainDraft();
    try{repair=repairRequests.begin(key,data,receiver,drafts.get(key));}
    catch(error){
     if(inPlace) showSaveFailure(error.message);
     else showActionFailure(notice,error.message);
     return;
    }
   }
   if(!retry){
     if(!changesPriority && !rejectsRepair && (!preset || parkForDelivery)) unconfirmed.add(attempt);
   }
   if(action==='park' || (action==='schedule' && schedule.startChanged)) scheduleEditor?.retainDate();
   retainDraft();
   const carriesActionWords=['read','park','unpark','unschedule','top'].includes(data.get('action')) && data.get('words').trim();
   const priorityWithWords=action==='top' && Boolean(carriesActionWords);
   if(priorityWithWords) rememberPriorityWords(data);
   const stampAtSubmit=draftStamp;
   const clearConfirmedDraft=()=>{
    const clearSchedule=scheduleWrite || Boolean(schedule?.scope);
    const remove=action==='remove';
    if(!clearSchedule && !remove) return;
    unconfirmed.delete(attempt);
    const latest=drafts.get(key);
    if(draftStamp!==stampAtSubmit || latest?.stamp!==stampAtSubmit) return;
    const clearWords=remove && latest.words===attempt.words && words.value===attempt.words;
    if(clearWords) words.value='';
    drafts.set(key,{...latest,words:clearWords ? '' : latest.words,
     schedule:clearSchedule ? undefined : latest.schedule});
    retiredDraft=true;
    if(clearWords) persistDraft();
   };
   const request=view.startItemRequest(key);
   latestListRequests.set(key,request);
   const latestRequest=()=>latestListRequests.get(key)===request;
   const currentRequest=()=>latestRequest() && view.currentItemRequest(request);
   const previousReport=linkedReviewDrafts.get(key);
   if(previousReport?.listRead){
    linkedReviewDrafts.delete(key);
    const tableRow=view!==tableView && rowIn(content,key);
    if(tableRow && tableView.actionNotice(tableRow)===previousReport.message)
     tableView.showActionResult(tableRow,undefined,'Item '+tableRow.dataset.number,{kind:'success',message:''});
   }
   startListSave();
   if(clearsPriority) clearsAwaitingSnapshot.add(key);
   let priority=null;
   const hadFocus=asksQuestion && recordDetails(item).contains(document.activeElement);
   const focus=submitter===document.activeElement ? submitter : null;
   let focusChoice;
   const trackFocus=event=>{if(event.target!==document.body) focusChoice=event.target;};
   if(hadFocus) document.addEventListener('focusin',trackFocus);
   let saved=false,refused=false,retried=false,stale=false,focusParkedAfterClose=false,focusDraft=false,nextForm;
   let removeConfirmedClosed=false;
   let refreshQuestionUpdate=false,linkedAnswerChanged=false;
   let refreshRefusal=false;
   let refreshListToken=false;
   let repairDelivered=false,pendingRepairDelivery;
   const clearsUnread=action==='read' || usesWords && (!asksQuestion || item.dataset.questionItem===undefined);
   const unreadBefore=item.dataset.unread,wasVisible=!item.hidden;
   const releasesLink=action==='read' || parks || scheduleWrite || rejectsRepair ||
    action==='remove' || (action==='unpark' && heldSave);
   let restoreLink,clearPreview;
   const clearUnparkPreview=()=>{
    if(pendingUnparks.get(key)!==request) return;
    pendingUnparks.delete(key);
    tableView.applyAction();
   };
   const startSubmission=()=>{
    setCardSubmitting(form,true,recordDetails(item));
    if(closesItem) closingListForms.add(form);
    else if(changesPriority) priority=beginPrioritySave(item,action);
    else syncPriorityButton(item,form);
    showActionFailure(notice);
    if(closeInBackground){
     const chip=chipFor(item.dataset);
     if(chip) item.dataset.studioActionChip=chip;
     showListState(item,'Closed');
     if(unpark) unpark.hidden=true;
     syncUnread(item,form,false,0);
    }else if(inPlace && !changesPriority){
     const label=parkForDelivery ? 'Parked until delivery' : studioActionPreviews[action];
     clearPreview=previewStudioAction(item,label,{parking:changesParking,read:clearsUnread});
    }else if(!inPlace && parks && action!=='schedule'){
     item.dataset.parked=parkForDelivery ? deliveryParking : 'true';
     item.dataset.askedAfterPark='false';
    }
    if(clearsUnread && !inPlace) item.dataset.unread='false';
    if(heldSave && !inPlace) item.dataset.undoPending='true';
    if(releasesLink && !inPlace) restoreLink=view.releaseLink(key);
    if(action==='unpark'){
     pendingUnparks.set(key,request);
     tableView.applyAction();
    }
    return view.startAction(item,{redraw:!changesPriority && !inPlace});
   };
   const submission=changesPriority ? startSubmission() : view.preserveRecordRowTop(startSubmission);
   let stateBeforeRepair;
   const hold=holdCard(item,(hidden,undoEnded)=>{
    // Show Working when Undo ends. Keep the prior state until the server confirms the save.
    if(undoEnded && rejectsRepair && latestRequest()){
     stateBeforeRepair=item.dataset.state;
     clearPreview?.();
     showListState(item,'Working');
    }
    if(hidden || rejectsRepair) view.applyAction();
   },{hideDuringUndo:!inPlace,releaseAtUndoEnd:rejectsRepair && !dismissInline,
    companions:dismissInline ? [inlineHost] : []});
   const hidUnread=clearsUnread && wasVisible && item.hidden;
   const showUnparkResult=result=>{
    // The fading Undo message alone confirms a held, cleared Unpark.
    const undoConfirms=heldSave && result.unpark_outcome==='cleared';
    const message=undoConfirms ? '' : unparkMessages[result.unpark_outcome] ?? 'Unpark result unavailable';
    const label='Item #'+item.dataset.number;
    const hiddenMessage=undoConfirms ? undefined : result.unpark_outcome==='cleared' ? label+' unparked.' : label+': '+message+'.';
    view.showActionResult(item,submission,label,{kind:'success',message,hiddenMessage});
   };
   const repairDeliveryMessage=(result,delivered)=>delivered ? '' :
     result.delivery_pending ? 'Saved. Delivery is pending.' :
     !result.not_fixed_receipt ? 'Saved. Delivery status is unavailable.' :
     result.send_failure || 'Saved. The sender has not confirmed delivery.';
   const reportRepairDelivery=(result,delivered)=>{
    if(result.delivery_pending) return;
    const message=repairDeliveryMessage(result,delivered);
    if(message) showDeliveryFailure(message);
    if(inlineHost && latestRequest()) inlineHost.dispatchEvent(new CustomEvent('list-item-delivery',{
     detail:{key,message:message && 'Item #'+item.dataset.number+': '+message}}));
   };
   const showRepairDelivery=(row,resultView,result,delivered)=>{
    const message=inPlace && !result.delivery_pending ? '' : repairDeliveryMessage(result,delivered);
    const label='Item #'+row.dataset.number;
    resultView.showActionResult(row,submission,label,{kind:'success',message,
     hiddenMessage:message ? label+': '+message : undefined});
   };
   const showSavedActionResult=result=>{
    if(action==='unpark'){
     showUnparkResult(result);
    }else if(rejectsRepair){
     showRepairDelivery(item,view,result,repairDelivered);
    }else if(action==='tell' && !stale){
     view.showActionResult(item,submission,'Item #'+item.dataset.number,{kind:'success',message:''});
    }else view.applyAction();
   };
   const followRepairDelivery=async pending=>{
    function currentCard(){
     const card=activeListCard?.item?.dataset.key===key ? activeListCard : null;
     return {row:card?.item ?? rowIn(content,key),resultView:card?.view ?? tableView};
    }
    const sync=()=>recordDetails(currentCard().row)?.querySelector('[data-feedback-form]')?.syncRepair?.();
    if(inlineHost && ++pendingInlineRepairDeliveries===1)
     inlineHost.setAttribute('data-repair-delivery-pending','');
    try{
     sync();
     const outcome=await pending.catch(error=>({error:error.message}));
     const result=outcome.result ?? {not_fixed_receipt:{state:'accepted'},
      send_failure:'Saved. '+(outcome.error || 'Delivery status is unavailable.')};
     reportRepairDelivery(result,outcome.delivered);
     if(outcome.clearDraft) clearSentDraftFields(repair.payload.stamp,repair.payload.words);
     sync();
     const {row,resultView}=currentCard();
     if(row && latestRequest()) showRepairDelivery(row,resultView,result,outcome.delivered);
    }finally{
     if(inlineHost && --pendingInlineRepairDeliveries===0){
      inlineHost.removeAttribute('data-repair-delivery-pending');
      publishListItemIdle();
     }
    }
   };
   const reportReadFailure=error=>{
    const body=new URLSearchParams({row:keeper+'/'+id,keeper,id,
     request:data.get('request'),token:data.get('token'),feedback:data.get('words'),
     failure_attempt:saveAttempt,reason:error.message});
    const edit={draft:{feedback:data.get('words')}};
    if(latestRequest()){
     const draft={edit,failureAttempt:saveAttempt,message:reviewSaveUnknown,listRead:true,request,
      settle(result){
       if(!latestRequest()) return;
       const card=activeListCard?.item?.dataset.key===key ? activeListCard : null;
       const tableRow=tableView.openItem?.dataset.key===key ? tableView.openItem : rowIn(content,key) ?? item;
       const row=card?.item ?? tableRow,resultView=card?.view ?? tableView;
       const label='Item '+row.dataset.number;
       const showResult=notice=>{
        if(card && view===tableView) tableView.showActionResult(tableRow,undefined,label,notice);
        resultView.showActionResult(row,undefined,label,notice);
       };
       const currentForm=recordDetails(row)?.querySelector('[data-feedback-form]');
       if(!reviewReceiptSavedWords(result)){
        if(result.outcome==='missing' || result.outcome==='refused'){
         draft.message=saveFailureMessage;
         showResult({kind:'failure',message:draft.message,hiddenMessage:label+': '+draft.message});
        }
        if(currentForm) showListReadFailure(currentForm.querySelector('[data-send-status]'),draft);
        return;
       }
       unconfirmed.delete(attempt);
       clearSavedDraft(stampAtSubmit,attempt.words);
       showResult({kind:'success',message:''});
       refreshAfterListSave(true);
      }};
     linkedReviewDrafts.set(key,draft);
    }
    linkedReviewSaveReports.add(saveAttempt,{body,edit,outcomeUnknown:true,deliveryFailed:showDeliveryFailure});
   };
   const post=async()=>{
    if(repair){
     const outcome=await repairRequests.send(key,actionPath,hold,repair.resume);
     if(outcome.refusal){refused=true;throw new Error(outcome.refusal);}
     if(outcome.error) throw new Error(outcome.error);
     repairDelivered=outcome.delivered;
     pendingRepairDelivery=outcome.delivery;
     saved=true;
     stale=!currentRequest();
     if(outcome.clearDraft) clearSentDraftFields(repair.payload.stamp,repair.payload.words);
     return outcome.result;
    }
    const options={method:'POST',body:data,
     retryPost:!clearsPriority,renewExpiredHold:Boolean(retry && parks && !retried)};
    if(clearsPriority && retried) options.keepalive=false;
    if(saveAttempt) options.headers={[reviewSaveAttemptHeader]:saveAttempt};
    const requestTimeoutSeconds=listRequestSeconds();
    const shownReceiver=saveAction || asksQuestion || changesPriority ? null : receiver;
    const signatureRevision=++listSignatureRevision;
    const response=await (backgroundSave
     ? postBackgroundAction(hold,actionPath,{...options,requestTimeoutSeconds},shownReceiver,{
      followDelivery:followCloseDelivery && (delivery=>followCloseDelivery(delivery,deliveryLabel)),
      undoLabel:itemLabel,deliveryFinished:inlineHost ? undefined : result=>{
       if(result.send_failure) showDeliveryFailure(result.send_failure);
      }})
     : action==='works' || usesWords || heldSave
     ? hold.post(actionPath,{...options,requestTimeoutSeconds},shownReceiver)
     : fetch(actionPath,{...options,signal:listRequestSignal()}));
    if(!questionRead){
     refused=!priorityWithWords && !(clearsPriority && retried) && !response.ok && (response.status<500 ||
      (!carriesActionWords && !asksQuestion && !parkingReceipt && !clearsPriority && action!=='remove'));
     if(!changesPriority && !parkingReceipt) saved=response.ok;
    }
    const result=await readListActionResult(response,signatureRevision).catch(error=>{
     if(questionRead) throw new Error(reviewUnreadableSave);
     throw error;
    });
    const holdRefused=response.headers?.get('X-Send-Hold')==='refused';
    if(holdRefused) refused=true;
    if(listHoldMissing(response,result)) refused=false;
    if(questionRead && response.status===404 && result?.hold_state===reviewHeldUndone) throw new SendUndone();
    if(questionRead) refused=holdRefused || (!response.ok && response.status<500 &&
     !listHoldMissing(response,result) && !result?.failure_attempt);
    if(questionRead && response.ok && result?.words_saved!==true){
     throw new Error(reviewUnreadableSave);
    }
    if(questionRead && response.ok){
     saved=true;
     if(latestRequest()) linkedReviewDrafts.delete(key);
    }
    linkedAnswerChanged=result?.linked_answer_changed===true;
    if(questionRead && !response.ok){
     refreshQuestionUpdate=currentRequest() && view===tableView && isActiveStudioQuestion(item) &&
      (result.reason==='The question changed. Check it again before marking it read.' ||
       result.reason===''' + json.dumps(the_list.NEW_ANSWER_REFUSAL) + r''');
     throw new Error(result.reason || 'HTTP '+response.status);
    }
    if(saved && (usesWords || questionRead)) clearSavedDraft(stampAtSubmit,attempt.words);
    stale=!currentRequest();
    if(priorityWithWords){
     const matches=result?.priority_request===data.get('request');
     refused=holdRefused || (response.status===400 && Boolean(result?.reason)) ||
      (response.status===409 && matches && result.priority_outcome==='not_saved');
     if(refused){
      forgetPriorityWords(key,data.get('request'));
      bindActionWordsRetries(item,form);
      throw new Error(result.reason || 'The priority request did not save.');
     }
     if(response.status!==200 || !matches || result.priority_outcome!=='saved' || result.words_receipt!==true)
      throw new Error(result?.reason || 'The server has not confirmed the priority save.');
    }
    if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
    if(changesPriority && result.state!=='saved')
     throw new Error(result.reason || 'The server has not confirmed the priority save.');
    return result;
   };
   const readSavedItem=async()=>{
    const query=new URLSearchParams({'item-state':data.get('id'),keeper:data.get('keeper'),
     'park-request':attempt.request});
    try{
     const signatureRevision=++listSignatureRevision;
     const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
     if(response.ok) return await readListActionResult(response,signatureRevision);
    }catch(_){}
   };
   try{
    let result;
    try{result=await post();}
    catch(error){
     if((!parkingReceipt && !clearsPriority) || refused || error instanceof SendUndone) throw error;
     if(parkingReceipt) await new Promise(resolve=>setTimeout(resolve,Number(content.dataset.parkRetrySeconds)*1000));
     if(clearsPriority && !latestRequest()) return;
     retried=true;
     result=await post();
    }
    // Each request owns its delivery result. Only the latest request updates the row.
    if(rejectsRepair) reportRepairDelivery(result,repairDelivered);
    else if(result?.send_failure) showDeliveryFailure(result.send_failure);
    if(result?.words_receipt){
     void checkActionWords(item,submission,data,{check:result.delivery,
      showFailure:result.send_failure || inPlace && result.delivery_pending ? ()=>{} :
       inPlace ? showDeliveryFailure : undefined});
    }
    if(!latestRequest()) return;
    delete item.dataset.undoPending;
    saved=true;
    if(repair?.resume && listSignatures.get(item.dataset.itemId)?.revision>result.signatureRevision){
     stale=true;
     return;
    }
    if(action!=='unpark') clearPreview?.();
    delete item.dataset.studioActionChip;
    if(inPlace && releasesLink) view.releaseLink(key);
    if(action==='remove' && result.detail_unavailable){
     const current=await readSavedItem();
     if(!latestRequest()) return;
     stale=!currentRequest();
     if(current?.item_state==='Closed') result={...result,...current,detail_unavailable:false};
    }
    removeConfirmedClosed=action==='remove' && result?.item_state==='Closed';
    if(clearsPriority) return;
    priority?.confirm(result);
    if(!result.words_receipt && result.send_failure && carriesActionWords){
     hold.restore();
     applySavedState(result,{metadataOnly:true});
     showActionFailure(notice,result.send_failure);
     retainDraft();persistDraft();
     return;
    }
    clearStudioQuestionUpdate(item);
    const reopened=stale && view.openItem?.dataset.key===key;
    if(!reopened || !removeConfirmedClosed) clearConfirmedDraft();
    if(stale){
     if(reopened && !removeConfirmedClosed) return;
     hold.restore();
     view.preserveRecordRowTop(()=>{
      const currentForm=reopened && recordDetails(view.openItem)?.querySelector('[data-feedback-form]');
      (currentForm?.applySavedState ?? applySavedState)(result,{metadataOnly:!reopened});
      showSavedActionResult(result);
     });
     return;
    }
    const closes=parks || scheduleWrite || action==='remove' || result.detail_closed;
    if(closes){
     hold.restore();
     view.preserveRecordRowTop(()=>{
      if((scheduleWrite || schedule?.scope) && result.detail_html && result.detail_revision)
       presentListDetail(item,result,view);
      nextForm=applySavedState(result,{keepDetailFocus:changesParking,hasDetail:true});
      closeSavedCard();
      view.applyAction();
      if(result.detail_unavailable)
       view.showActionResult(item,submission,failureLabel,
        {kind:'failure',message:'Saved; the item could not refresh.'});
     });
     return;
    }
    if(!rejectsRepair) view.startDeliveryWindow(request,result);
    let revision=result.detail_revision,text=result.detail_html ?? result.waiting_details_html;
    let signatureRevision=result.signatureRevision;
    if(typeof text!=='string' && ('delivery_pending' in result || revision || result.detail_unavailable)){
     revision='action:'+attempt;
     ({text}=await readListDetail(key,revision));
     signatureRevision=undefined;
    }
    stale=!currentRequest();
    if(stale) return;
    const hasDetail=typeof text==='string' && Boolean(revision);
    hold.restore();
    view.preserveRecordRowTop(()=>{
     nextForm=applySavedState(result,{keepDetailFocus:changesParking,hasDetail});
     if(action==='unpark' && result.unpark_outcome==='cleared'){
      until.value='';
      scheduleEditor?.retainDate();
     }
     if(hasDetail){
      if(!rejectsRepair) unconfirmed.delete(attempt);
      retainDraft();
      installSavedListDetail(request,revision,text,{signatureRevision},view);
     }
     showSavedActionResult(result);
     if(dismissInline) closeSavedCard();
     else if(wasVisible && item.hidden && view.opened.has(key)){
      const focus=document.activeElement;
      const inside=recordDetails(item).contains(focus);
      focusParkedAfterClose=focusUnpark && (inside || focus===document.body);
      view.closeCard(key);view.applyAction();
      if(hadFocus && listOwnsFocus() && (inside || focus===document.body)) focusAfterQuestion(item);
     }
    });
   }catch(error){
    view.preserveRecordRowTop(()=>{
     clearPreview?.();
     clearUnparkPreview();
     if(latestRequest()) delete item.dataset.studioActionChip;
    });
    stale=!currentRequest();
    refreshListToken=refused && error.message===listTokenRefusal;
    // An undone send saved nothing, so the item returns to its state before Send and keeps the words.
    const undone=error instanceof SendUndone;
    if(undone && priorityWithWords){
     forgetPriorityWords(key,data.get('request'));
     bindActionWordsRetries(item,form);
    }
    const unknownRead=questionRead && !saved && !refused && !undone;
    const checkWords=carriesActionWords && !undone && !refused && (!questionRead || saved);
    if(checkWords && (!parkingReceipt || saved))
     void checkActionWords(item,submission,data,{unknown:true,showFailure:inPlace ? showDeliveryFailure : undefined});
    if(!latestRequest()){
     if(unknownRead) reportReadFailure(error);
     if(checkWords && parkingReceipt && !saved)
      void checkActionWords(item,submission,data,{unknown:true,showFailure:inPlace ? showDeliveryFailure : undefined});
     return;
    }
    delete item.dataset.undoPending;
    focusDraft=undone;
    if(undone) refused=true;
    if(saved){
     clearConfirmedDraft();
     if(stale) return;
     if(hold.restore()) view.applyAction();
     view.preserveRecordRowTop(()=>{
      if(parkingReceipt || action==='remove'){
       if(action==='remove' && schedule?.scope!=='this') closedKeys.add(key);
       closeSavedCard();
       view.showActionResult(item,submission,failureLabel,
        {kind:'failure',message:'Saved; the item could not refresh.'});
      }else view.savedItemError(request);
     });
     return;
    }
    const wasHidden=item.hidden;
    let current;
    if((!refused || retried) && (parkingReceipt || action==='remove')){
     current=await readSavedItem();
     stale=!currentRequest();
     // A failed read back after a retry does not show that the server refused the park.
     if(retried && !current) refused=false;
    }
    if(carriesActionWords && parkingReceipt && !undone && !refused)
     void checkActionWords(item,submission,data,{unknown:current?.park_request_saved!==true,
      showFailure:inPlace ? showDeliveryFailure : undefined});
    if(!latestRequest()) return;
    hold.restore();
    view.preserveRecordRowTop(()=>{
     if(stateBeforeRepair!==undefined && !saved){
      // A Not fixed that the server did not save keeps the row in its earlier state.
      showListState(item,stateBeforeRepair);
      view.applyAction();
     }
     let restore=refused || releasesLink,confirmedByReadback=false;
     if(parkingReceipt || action==='remove'){
      if(current){
       applySavedState(current,{metadataOnly:true});
       removeConfirmedClosed=action==='remove' && current.item_state==='Closed';
       const receipt=action==='remove' ? current.remove_request_saved : current.park_request_saved;
       confirmedByReadback=receipt===true || !scopedRemove && confirmed.state==='Closed';
       restore=!confirmedByReadback && confirmed.state!=='Closed';
       if(confirmedByReadback){
        saved=true;
        const reopened=stale && view.openItem?.dataset.key===key;
        if(action!=='remove' || (receipt===true && !reopened)) clearConfirmedDraft();
       }
       if(!stale) presentListDetail(item,current,view);
       if((!stale && confirmedByReadback) || removeConfirmedClosed) closeSavedCard();
       if(confirmedByReadback) view.applyAction();
      }else{
       syncConfirmed(stale);
       if(closeInBackground) showListState(item,confirmed.state,confirmed.marks);
       restore=confirmed.state!=='Closed';
      }
     }else if(clearsUnread) item.dataset.unread=unreadBefore;
     if(restore) restoreLink?.();
     if(!confirmedByReadback){
      refreshRefusal=refused && !undone;
      if(!stale && (refused || hidUnread) && !view.opened.size) view.openCard(key);
      const refusedWords=data.get('words') || data.get('schedule_words');
      if(!refreshQuestionUpdate || linkedAnswerChanged || refusedWords?.trim()){
       const prefix=refused ? 'Not saved: ' : repairRequests.get(key)?.accepted && rejectsRepair
        ? 'Delivery not confirmed: ' : 'Save not confirmed: ';
       if(unknownRead){
        // Keep the message with the item so a save receipt can clear it.
        view.showActionResult(item,undefined,itemLabel,
         {kind:'failure',message:reviewSaveUnknown,hiddenMessage:itemLabel+': '+reviewSaveUnknown});
        if(inPlace) showSaveFailure(reviewSaveUnknown);
       }else{
        const reason=refused ? unsentListWords(error.message,refusedWords) : error.message;
        const message=undone ? error.message : prefix+reason;
       if(inPlace && !undone) showSaveFailure(message);
        else view.showActionResult(item,submission,undone ? itemLabel : failureLabel,
         {kind:undone ? 'undone' : 'failure',message});
       }
      }
     }
     // The return animation uses the confirmed sort keys.
     if(!saved && refused && wasHidden && !item.hidden) view.applyAction();
    });
    if(unknownRead) reportReadFailure(error);
   }
   finally{
    clearPreview?.();
    clearUnparkPreview();
    if(latestRequest()) delete item.dataset.studioActionChip;
    if(hold.restore()) view.applyAction();
    if(!rejectsRepair && (saved || refused)) unconfirmed.delete(attempt);
    view.preserveRecordRowTop(()=>{
     closingListForms.delete(form);
     if(latestRequest() && removeConfirmedClosed) clearItemPriorityDisplay(item,data.get('keeper'));
     priority?.finish(saved);
     if(!clearsAwaitingSnapshot.has(key)){
      const closed=closedKeys.has(key) && item.dataset.questionItem===undefined;
      const active=view.openItem?.dataset.key===key ? view.openItem : item;
      const controls=stale && !closed ? form : (recordDetails(active) ?? form);
      if(closed){
       delete form.dataset.sending;
       controls.querySelectorAll('button').forEach(button=>button.disabled=true);
      }else setCardSubmitting(form,false,controls);
      syncPriorityButton(active,controls.querySelector('[data-feedback-form]') ?? form);
      (controls.querySelector('[data-feedback-form]') ?? form).syncRepair?.();
     }
     if(!stale) retainDraft();
     if(nextForm && !stale){
      bindFeedbackForm(nextForm,view);
      if(currentRequest())
       view.showDraftCopy(drafts.get(key)?.words,nextForm.elements.words?.type==='textarea');
     }
    });
    if(!stale && focusUnpark && listOwnsFocus() &&
       (focusParkedAfterClose || document.activeElement===document.body || document.activeElement===unpark)){
     const currentUnpark=recordDetails(item).querySelector('[value="unpark"]:not([hidden])');
     const target=saved && item.hidden ? content.querySelector('[data-filter-row="show"] [aria-pressed="true"]')
      : currentUnpark ?? item.querySelector('.list-toggle');
     if(target?.getClientRects().length){
      target.focus({preventScroll:true});
      if(saved && item.hidden){
       const status=content.querySelector('[data-hidden-action-status]');
       const top=target.getBoundingClientRect().top;
       const inset=stuckPageActionsBottom()+12;
       if(top<inset || status.getBoundingClientRect().bottom>innerHeight)
        scrollBy({top:Math.floor(top-inset),behavior:'instant'});
      }
     }
    }
    if(!stale && !saved && parks && !(inPlace && refreshRefusal)){
     await view.settled();
     if(listOwnsFocus() && document.activeElement===document.body && parkToggle.getClientRects().length && !parkToggle.disabled){
      parkToggle.focus({preventScroll:true});
     }
    }
    if(focusDraft && currentRequest()){
     await view.rowSettled(item);
     if(currentRequest())
      recordDetails(item).querySelector('textarea[name="words"]')?.focus();
    }
    if(!stale && hadFocus && !item.hidden && document.activeElement===document.body)
     await view.rowSettled(item);
    if(pendingRepairDelivery) void followRepairDelivery(pendingRepairDelivery);
    saving--;pageRefresh.changed();
    if(hadFocus){
     document.removeEventListener('focusin',trackFocus);
     if(!stale && listOwnsFocus()){
      if(item.hidden && (!focusChoice || recordDetails(item).contains(focusChoice))) focusAfterQuestion(item);
      else if(!item.hidden && (!focusChoice?.isConnected || focusChoice===submitter) &&
       (document.activeElement===document.body || document.activeElement===submitter)){
       const target=!saved && submitter?.matches(':enabled') ? submitter : item.querySelector('.list-toggle');
       target.focus({preventScroll:true});
      }
     }
    }
    if(refreshRefusal && !clearsPriority && view!==tableView && currentRequest())
     await refreshRefusedListOverlay(item,view,{focus});
    if(inPlace && refreshRefusal && currentRequest()) restoreFocus?.();
    refreshAfterListSave(latestRequest() && (refreshListToken || refreshQuestionUpdate || linkedAnswerChanged || refreshRefusal && view!==tableView || changesPriority || action==='remove' || stale || Boolean(view.deliveryRequest()) ||
      (saved && (changesParking || item.dataset.waitingForAnswer!=='true')) ||
      (!saved && (refused && asksQuestion || !refused && (parkingReceipt || action==='remove')))));
   }
  };
  form.submitFollowupAfterUpdate=restoreFocus=>{
   if(ask && !ask.disabled) void submit(ask,restoreFocus);
  };
  form.addEventListener('submit',event=>{
   event.preventDefault();
   if(hiddenListControl(form)) return;
   void submit(event.submitter);
  });
}
// A words retry uses the saved delivery identity and never submits the action again.
const unresolvedActionWords=new Map();
const readingSavedWords=new Map();
// Only the last started check of a delivery applies, so a late status reply cannot undo a newer retry.
const latestActionWordsChecks=new Map();
const priorityWordsStorage='studio-priority-words/';
function retainPriorityWords(data){
 const key=data.get('keeper')+'/'+data.get('id'),identity=data.get('request');
 const records=unresolvedActionWords.get(key) ?? new Map();
 records.set(identity,{data,path:actionPath,priority:true});
 unresolvedActionWords.set(key,records);
 return priorityWordsStorage+key+'/'+identity;
}
function rememberPriorityWords(data){
 const name=retainPriorityWords(data);
 try{sessionStorage.setItem(name,data.toString());}catch(_){}
}
function forgetPriorityWords(key,identity){
 const records=unresolvedActionWords.get(key);
 records?.delete(identity);
 if(!records?.size) unresolvedActionWords.delete(key);
 try{sessionStorage.removeItem(priorityWordsStorage+key+'/'+identity);}catch(_){}
}
try{
 for(const name of Object.keys(sessionStorage)){
  if(!name.startsWith(priorityWordsStorage)) continue;
  const data=new URLSearchParams(sessionStorage.getItem(name));
  if(data.get('action')==='top' && data.has('keeper') && data.has('id') &&
     data.has('request') && data.has('token')) retainPriorityWords(data);
 }
}catch(_){}
function bindActionWordsRetries(item,form){
 const host=form ?? recordDetails(item)?.querySelector('[data-saved-words-retries]')?.parentElement;
 if(!host) return;
 host.querySelector('[data-action-words-retries]')?.remove();
 const records=unresolvedActionWords.get(item.dataset.key);
 if(!records?.size) return;
 const controls=document.createElement('ul');
 controls.dataset.actionWordsRetries='';
 for(const retry of records.values()){
  const row=document.createElement('li');
  row.dataset.wordsRetry='';
  const context=document.createElement('div');
  context.id='words-retry-'+item.dataset.key+'-'+controls.childElementCount;
  if(retry.go && retry.preview?.what){
   const what=document.createElement('div');
   what.dataset.wordsRetryWhat='';
   what.textContent='What: '+retry.preview.what;
   context.append(what);
  }
  const recipients=retry.preview?.recipients ?? [];
  if(recipients.length){
   const to=document.createElement('strong');
   to.dataset.wordsRetryRecipients='';
   to.textContent='To '+recipients.join(' and ');
   context.append(to);
  }
  const words=document.createElement('div');
  words.dataset.wordsRetryText='';
  words.textContent=retry.preview?.words ?? retry.data.get('words') ?? '';
  context.append(words);
  const button=document.createElement('button');
  button.type='button';
  button.textContent=retry.go ? 'Retry Go delivery' : 'Retry words';
  button.setAttribute('aria-describedby',context.id);
  button.onclick=async()=>{
   button.disabled=true;
   await checkActionWords(item,tableView.startAction(item),retry.data,{...retry,retry:true});
  };
  row.append(context,button);
  controls.append(row);
 }
 host.append(controls);
}
async function restoreSavedWordsRetries(item,source){
 const key=item.dataset.key;
 if(!source || source.hasAttribute('data-loaded') || readingSavedWords.has(key)) return;
 const checked=new Set();
 readingSavedWords.set(key,checked);
 try{
  const signed=await listEditFields(key,item.dataset.itemId);
  const query=new URLSearchParams({...signed,'item-state':signed.id,'words-retries':'1'});
  const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  if(!response.ok) return;
  const {words_retries:retries}=await response.json();
  if(!Array.isArray(retries)) return;
  source.setAttribute('data-loaded','');
  const records=unresolvedActionWords.get(key) ?? new Map();
  for(const {kind,fields,preview} of retries){
   const go=kind==='go',priority=kind==='priority',identity=go ? fields.ask : fields.request;
   const existing=records.get(identity);
   if(existing){existing.preview ??= preview;continue;}
   if(checked.has(identity)) continue;
   const data=new URLSearchParams(fields);
   if(go) data.set('page',location.href);
   records.set(identity,{data,path:go ? goPath : actionPath,go,priority,preview});
  }
  if(!records.size) return;
  unresolvedActionWords.set(key,records);
  const active=tableView.openItem;
  if(active?.dataset.key===key) bindActionWordsRetries(active,recordDetails(active)?.querySelector('[data-feedback-form]'));
 }catch(_){}finally{
  readingSavedWords.delete(key);
 }
}
async function checkActionWords(item,submission,data,{path=actionPath,go=false,check,unknown=false,retry=false,
 priority=data.get('action')==='top',showFailure}={}){
 const key=item.dataset.key,identity=data.get(go ? 'ask' : 'request');
 const latestKey=JSON.stringify([key,go,identity]),latest={};
 latestActionWordsChecks.set(latestKey,latest);
 const previousRecords=unresolvedActionWords.get(key) ?? new Map();
 const previous=previousRecords.get(identity);
 const checking=priority || previous ? {data,path,go,priority,preview:previous?.preview} : undefined;
 if(checking){
  previousRecords.set(identity,checking);
  unresolvedActionWords.set(key,previousRecords);
 }
 let options={signal:listRequestSignal()};
 if(go || retry){
  const request=new URLSearchParams(data);
  request.set(go ? 'delivery-mode' : 'action',go ? (retry ? 'retry' : 'status') : 'retry-words');
  if(priority && retry) request.set('priority-words','1');
  if(check) request.set('delivery',check);
  options={...options,method:'POST',body:request};
 }else{
  const query=new URLSearchParams({'item-state':data.get('id'),'words-status':'1'});
  for(const field of ['keeper','id','request','token']) query.set(field,data.get(field));
  if(check) query.set('delivery',check);
  path+='?'+query;
  options.cache='no-store';
 }
 let result={},error='';
 try{
  const response=await fetch(path,options);
  const payload=await response.json();
  if(!payload || typeof payload!=='object' || Array.isArray(payload))
   throw new Error('The saved words status is unavailable.');
  result=payload;
  if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
  if(priority && response.status!==200) throw new Error('The priority result is unavailable.');
  if(checking && !Object.hasOwn(result,'words_receipt'))
   throw new Error('The saved words status is unavailable.');
 }catch(failure){error=failure.message;}
 if(latestActionWordsChecks.get(latestKey)!==latest) return;
 latestActionWordsChecks.delete(latestKey);
 if(!checking && !error && !Object.hasOwn(result,'words_receipt')) return;
 const records=unresolvedActionWords.get(key) ?? new Map();
 if(checking && records.get(identity)!==checking) return;
 readingSavedWords.get(key)?.add(identity);
 const priorityProof=priority && !error && result.priority_request===identity;
 const priorityRefused=priorityProof && result.priority_outcome==='not_saved' && result.words_receipt===false;
 const prioritySaved=priorityProof && result.priority_outcome==='saved' && result.words_receipt===true;
 const priorityDelivered=prioritySaved && result.words_delivery==='delivered';
 const saveUnconfirmed=priority && !prioritySaved && !priorityRefused;
 const message=priorityRefused ? 'Not saved. The priority request did not apply.' :
  saveUnconfirmed ? 'The server has not confirmed the priority save.' :
  prioritySaved && !priorityDelivered ? (result.send_failure || 'The sender has not confirmed delivery.') :
  (unknown && !priority ? 'The action result is unknown. ' : '')+
   (error || result.send_failure || (result.words_receipt ? '' : 'No saved words delivery was found.'));
 const keep=priority ? !priorityRefused && !priorityDelivered :
  (error || result.send_failure) && (result.words_receipt || check || retry);
 if(keep){
  const preview=result.words_retry_preview ?? records.get(identity)?.preview;
  records.set(identity,{data,path:go ? path : actionPath,go,priority,preview});
 }else if(priority || result.words_receipt || !error)
  records.delete(identity);
 if(records.size) unresolvedActionWords.set(key,records);else unresolvedActionWords.delete(key);
 if(priorityRefused || priorityDelivered) forgetPriorityWords(key,identity);
 if(priority && (unknown || retry)) refreshAfterListSave(true);
 const active=tableView.openItem?.dataset.key===key ? tableView.openItem : item;
 bindActionWordsRetries(active,recordDetails(active)?.querySelector('[data-feedback-form]'));
 if(message.trim()){
  if(showFailure) showFailure(message.trim());
  else{
   showBackgroundActionFailure(message.trim(),undefined,{label:listItemLabel(item)});
   tableView.showActionResult(active,submission,'Item '+item.dataset.number,{kind:'failure',message:message.trim()});
  }
 }else if(retry && (!priority || priorityDelivered))
  tableView.showActionResult(active,submission,'Item '+item.dataset.number,{kind:'success',message:'Sent the saved words.'});
}

// Submit Go or Approved for one ask.
async function submitListGo(event){
 const form=event.target instanceof Element ? event.target.closest('form[data-go-form]') : null;
 if(!form) return;
 const view=listOverlay.contains(form) ? activeListCard?.view : tableView;
 if(!view || (view===tableView && !content.contains(form))) return;
 event.preventDefault();
 const item=recordFromDetail(form),box=form.closest('[data-ask]'),button=form.querySelector('button');
 if(button.disabled) return;
 const key=item.dataset.key,hadFocus=box.contains(document.activeElement);
 const signed=listSignatures.get(item.dataset.itemId),ask=box.dataset.ask,token=signed?.go[ask];
 if(!token) return;
 const data=new URLSearchParams({keeper:signed.keeper,id:signed.id,ask,token});
 const feedback=recordDetails(item)?.querySelector('[data-feedback-form] textarea[name=words]');
 data.set('page',location.href);
 data.set('words',feedback?.value ?? drafts.get(key)?.words ?? '');
 const wordsPath={path:form.action,go:true};
 button.disabled=true;
 startListSave();
 const submission=view.startAction(item);
 let saved=false,refused=false,refreshListToken=false;
 try{
  const response=await fetch(form.action,{method:'POST',body:data});
  refused=!response.ok && response.status<500;
  const result=await response.json();
  if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
  if(result.words_receipt) void checkActionWords(item,submission,data,{...wordsPath,check:result.delivery});
  saved=true;
  view.preserveRecordRowTop(()=>{
   const asks=box.parentElement;
   // A Go box becomes the line that says where the Go went; an approval box goes away.
   const sent=box.querySelector('template[data-go-sent]');
   if(sent) box.replaceWith(sent.content.cloneNode(true));
   else box.remove();
   if(!asks.children.length) asks.remove();
   // The row's feedback form applies the saved state, so a Go that sets Working moves the row as Mark read does.
   recordDetails(item).querySelector('[data-feedback-form]')?.applySavedState?.(result);
   view.applyAction();
   if(item.hidden && view.opened.has(key)){view.closeCard(key);view.applyAction();}
  });
  if(hadFocus && listOwnsFocus()){
   if(item.hidden) focusAfterQuestion(item);
   else (recordDetails(item)?.querySelector('[data-go-form] button') ?? item.querySelector('.list-toggle')).focus();
  }
 }catch(error){
  button.disabled=false;
  const reason=error instanceof Error ? error.message : String(error);
  refreshListToken=refused && reason===listTokenRefusal;
  view.showActionResult(item,submission,'Item '+item.dataset.number,
   {kind:'failure',message:refused ? 'Not sent: '+unsentListWords(reason,data.get('words')) : 'Send not confirmed: '+reason});
  if(!refused && data.get('words').trim())
   void checkActionWords(item,submission,data,{...wordsPath,unknown:true});
 }finally{
  saving--;
  refreshAfterListSave(saved || refreshListToken);
 }
}
document.addEventListener('submit',submitListGo);
let listCounts=null,reviewSaveVersion=0;
const listCountsSource=()=>content.querySelector('[data-list-counts-url]');
function presentReviewLinks(row,links,view=tableView){
 const target=recordDetails(row).querySelector('[data-list-review-links]');
 if(target && links && target.innerHTML!==links.innerHTML)
  view.updateItemDetail(row,detail=>detail.querySelector('[data-list-review-links]').replaceChildren(
   ...links.cloneNode(true).childNodes));
}
function rowIn(root,key){
 key=resolveListKey(root,key);
 return root.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
}
function loadListCounts(){
 const source=listCountsSource();
 if(!source || listCounts) return listCounts;
 listCounts=refreshListCounts(source);
 return listCounts;
}
async function readListCounts(source){
 try{
  const response=await fetch(source.dataset.listCountsUrl,{cache:'no-store',signal:listRequestSignal()});
  if(response.ok) return await response.text();
 }catch(_){}
 return undefined;
}
async function refreshListCounts(source){
 const pendingRows=()=>[...content.querySelectorAll('[data-list-review-version]')];
 const versions=new Map(pendingRows().map(row=>[row.dataset.key,row.dataset.listReviewVersion]));
 const saveVersion=reviewSaveVersion;
 const wasRequested=row=>saveVersion===reviewSaveVersion &&
  versions.get(row.dataset.key)===row.dataset.listReviewVersion;
 try{
  const markup=await readListCounts(source);
  // A failed read keeps the rows on Checking; the next page refresh reads them again.
  if(source!==listCountsSource() || markup===undefined) return;
  const rows=pendingRows().filter(wasRequested);
  const failure=content.querySelector('[data-list-linked-read-failure]');
  tableView.preserveRecordRowTop(()=>{
   const updates=fillListCounts(source,markup);
   if(failure) failure.hidden=!rows.length || !source.querySelector('[data-list-review-read-error]');
   updateLinkedRows(rows,updates);
  });
 }catch(_){}finally{
  listCounts=null;
  if(source!==listCountsSource() || pendingRows().some(row=>!wasRequested(row))) await loadListCounts();
 }
}
function fillListCounts(footer,markup){
 footer.innerHTML=markup;
 for(const retry of footer.querySelectorAll('[data-retry-list-read]'))
  retry.onclick=()=>void refreshListCounts(footer);
 const updates=new Map();
 for(const update of footer.querySelectorAll('template[data-list-review-key]')){
  updates.set(decodeURIComponent(update.dataset.listReviewKey),update);
  update.remove();
 }
 return updates;
}
function updateLinkedRows(rows,updates){
 const overlay=activeListCard?.item;
 for(const row of rows){
  const version=row.dataset.listReviewVersion;
  if(!version) continue;
  const update=updates.get(row.dataset.key);
  applyLinkedReviewUpdate(row,update,tableView);
  if(overlay?.dataset.key===row.dataset.key && overlay.dataset.listReviewVersion===version)
   applyLinkedReviewUpdate(overlay,update,activeListCard.view);
 }
}
function applyLinkedReviewUpdate(row,update,view){
 const summary=row.querySelector('[data-list-review-summary]');
 if(!update || update.dataset.listReviewVersion!==row.dataset.listReviewVersion){
  if(summary) summary.textContent=summary.dataset.listReviewSummary;
  return;
 }
 if(summary){
  summary.replaceChildren(...update.content.querySelector('[data-list-review-summary]').cloneNode(true).childNodes);
  summary.dataset.listReviewSummary='';
 }
 presentReviewLinks(row,update.content.querySelector('[data-list-review-links]'),view);
 if(!update.hasAttribute('data-list-review-read-incomplete')) delete row.dataset.listReviewVersion;
}
function keepRowBelowHeader(update){
 tableView.preserveRecordRowTop(()=>{
  update();
  measurePageActions();
 },{topInset:stuckPageActionsBottom});
}
function retainOpenStudioQuestion(item,next){
 if(!hasStudioQuestionUpdate(item,next) || !recordDetails(next).firstElementChild ||
    !recordDetails(item).querySelector('[data-list-item-content]')){
  if(item) clearStudioQuestionUpdate(item);
  return false;
 }
 const latest=next.cloneNode(true);
 for(const {name} of [...next.attributes]) if(!item.hasAttribute(name)) next.removeAttribute(name);
 for(const {name,value} of item.attributes) next.setAttribute(name,value);
 next.querySelector('.list-row').replaceWith(item.querySelector('.list-row').cloneNode(true));
 recordDetails(next).replaceChildren();
 offerStudioQuestionUpdate(item,latest);
 return true;
}
function applyStudioDelta(list,shown,delta,signatureRevision){
 const table=studioTable(list);
 if(!table || !shown?.rows || shown.etag!==delta.base) throw new Error('The Studio refresh has no matching page.');
 table.insertAdjacentHTML('beforeend',delta.rows);
 stampListSignatures(table,signatureRevision);
 const rows=new Map(shown.rows);
 for(const key of delta.removed) rows.delete(key);
 for(const [key,row] of readStudioRows(table)) rows.set(key,row);
 for(const row of [...table.tBodies]) row.remove();
 const order=delta.order ?? Array.from(shown.rows,([key,row])=>[key,row.order]);
 const next=new Map(),body=list.ownerDocument.createDocumentFragment();
 for(const [key,index] of order){
  const entry=rows.get(key);
  if(!entry || next.has(key)) throw new Error('The Studio refresh has an invalid row order.');
  next.set(key,{row:entry.row,order:index});
  const row=list.ownerDocument.importNode(entry.row,true);
  if(Number(row.dataset.order)!==index) row.dataset.order=index;
  body.append(row);
 }
 if(next.size!==rows.size) throw new Error('The Studio refresh is missing a row.');
 table.append(body);
 return next;
}
function finishListRefresh(){
 void loadListCounts();
 loadClosedRowsWhenShown();
 activeReview?.frame.contentWindow?.postMessage('console-shown',location.origin);
 reviewRefreshError.textContent='';
 reviewRefreshError.hidden=true;
}
async function refresh(_supersede=false,current=()=>true,pauseForTyping=()=>{}){
 const signal=listRequestSignal();
 const delivery=tableView.deliveryRequest();
 const params=new URLSearchParams();
 if(delivery) params.set('delivery',delivery.delivery);
 const query=params.size ? '?'+params : '';
 const shown=!query && !refreshNeeded && !parkExpiryOwed && !activeListCard && !activeReview &&
  shownVersion?.saveVersion===listSaveVersion ? shownVersion : null;
 const etag=shown?.etag;
 const headers=etag ? {'If-None-Match':etag} : undefined;
 if(shown?.rows) headers[studioDeltaHeader]='1';
 const requestStarted=performance.now();
 const signatureRevision=++listSignatureRevision;
 const response=await fetch(location.pathname+query,{cache:'no-store',signal,headers});
 const unchanged=Boolean(etag && response.status===304 && response.headers.get('ETag')===etag);
 if(!response.ok && !unchanged) throw new Error('HTTP '+response.status);
 const answeredAt=Date.now()/1000;
 void linkedReviewSaveReports.flush();
 const partial=response.headers?.get('Content-Type')===studioDeltaMedia;
 const delta=partial ? await response.json() : null;
 const markup=unchanged ? '' : delta ? delta.shell : await response.text();
 const beforeParse=pauseForTyping();
 if(beforeParse) await beforeParse;
 if(!current()) return;
 const page=unchanged ? null : new DOMParser().parseFromString(markup,'text/html');
 const fresh=page?.querySelector('[data-list]');
 await tableView.settled();
 let beforeApply=pauseForTyping();
 if(beforeApply) await beforeApply;
 if(!current()) return;
 const newer=reloadForNewScript(page ?? studioStatus.dataset.scriptVersion,
  ()=>inlineHost ? listItemHasWork() : saving>0 || listEditorOpen());
 if(newer || saving) return newer;
 const freshEtag=page?.querySelector('[data-page-status]')?.dataset.studioEtag;
 let rows;
 try{
  if(fresh && !delta) stampListSignatures(fresh,signatureRevision);
  rows=delta ? applyStudioDelta(fresh,shown,delta,signatureRevision) : studioRows(fresh,freshEtag);
 }catch(error){refreshNeeded=true;throw error;}
 if(fresh) decodeListKeys(fresh);
 if(listOverlayBlocksRefresh()){
  const {item,view}=activeListCard;
  if(!item) return;
  const revision=item.dataset.detailRevision;
  const overlayCurrent=()=>current() && !saving && view.openItem===item &&
   item.dataset.detailRevision===revision && !listEditorOpen(item);
  let snapshot=fresh && rowIn(fresh,item.dataset.key);
  if(!snapshot && inlineHost){
   try{snapshot=await readListRow(item.dataset.key,signal);}catch(_){return;}
  }
  if(!snapshot || !overlayCurrent()) return;
  // The table carries no detail, so load the overlay item's detail before the compare.
  if(!recordDetails(snapshot).firstElementChild){
   if(snapshot.dataset.listCardVersion===item.dataset.listCardVersion) return;
   try{await readListSnapshotDetail(item,snapshot);}
   catch(_){return;}
   if(!overlayCurrent()) return;
  }
  await refreshListOverlay(item,view,{snapshot,current:overlayCurrent});
  return;
 }
 const held=()=>newer || saving || listEditorOpen() ||
  document.querySelector('.list-schedule-dialog[open]') ||
  parkPickerBlocksRefresh() || listOverlayBlocksRefresh() ||
  (!_supersede && document.activeElement?.closest('[data-studio-question-card]') &&
   !hasStudioQuestionUpdate(tableView.openItem,fresh && tableView.openItem &&
    rowIn(fresh,tableView.openItem.dataset.key)));
 if(held()) return newer;
 if(unchanged){
  finishListRefresh();
  return {...shown.facts,answeredAt,aroundStatusDraw:keepRowBelowHeader};
 }
 if(!fresh) throw new Error('The page has no list.');
 const overlay=activeListCard?.item;
 let overlaySnapshot=overlay ? rowIn(fresh,overlay.dataset.key) : undefined;
 const readOpenDetail=(item,next,main=false)=>{
  if(!next || recordDetails(next).firstElementChild) return;
  const clearing=clearsAwaitingSnapshot.has(item.dataset.key);
  const sameKeeper=next.dataset.key===item.dataset.key;
  if(sameKeeper && main && !clearing && (!recordDetails(item).querySelector('[data-list-item-content]') ||
     next.dataset.listCardVersion===item.dataset.listCardVersion)) return;
  const question=pendingStudioQuestionUpdate?.latest;
  if(sameKeeper && !clearing && pendingStudioQuestionUpdate?.item===item && question.dataset.listCardVersion===next.dataset.listCardVersion){
   recordDetails(next).innerHTML=recordDetails(question).innerHTML;
   next.dataset.detailRevision=question.dataset.detailRevision;
   return;
  }
  return readListSnapshotDetail(item,next,{readSince:clearing ? requestStarted : undefined,retainDetailOnError:!clearing});
 };
 const overlayRead=overlay && !overlaySnapshot
  ? readListRow(overlay.dataset.key,signal).then(row=>{
   overlaySnapshot=row;
   return readOpenDetail(overlay,row);
  })
  : readOpenDetail(overlay,overlaySnapshot);
 for(;;){
  const open=tableView.openItem,session=tableView.openSession;
  const openRead=readOpenDetail(open,open && rowIn(fresh,open.dataset.key),true);
  if(!openRead && !overlayRead) break;
  const [detail,linkedDetail]=await Promise.allSettled([openRead,overlayRead]);
  await tableView.settled();
  beforeApply=pauseForTyping();
  if(beforeApply) await beforeApply;
  if(!current() || held() || overlay!==activeListCard?.item) return newer;
  if(linkedDetail.status==='rejected') throw linkedDetail.reason;
  if(open!==tableView.openItem || session!==tableView.openSession) continue;
  if(detail.status==='rejected') throw detail.reason;
  break;
 }
 const facts=pageRefreshFacts(page);
 refreshNeeded=false;
 keepRowBelowHeader(()=>applyListSnapshot(fresh,overlaySnapshot));
 shownVersion=studioVersion(freshEtag,facts,rows);
 finishListRefresh();
 if(delivery && response.headers?.get('X-Item-Delivery-Pending')==='false')
  tableView.finishDeliveryWindow(delivery);
 scheduleParkExpiry(facts,requestStarted);
 return {...facts,answeredAt:shownVersion ? answeredAt : undefined,aroundStatusDraw:keepRowBelowHeader};
}
function releaseClearForm(item){
 const detail=recordDetails(item);
 const form=detail?.querySelector('[data-feedback-form][data-sending]');
 if(!form || closedKeys.has(item.dataset.key)) return;
 setCardSubmitting(form,false,detail);
 syncPriorityButton(item,form);
 form.syncRepair?.();
}
function applyListSnapshot(fresh,overlaySnapshot){
 const field=listOwnsFocus() && content.contains(document.activeElement) ? document.activeElement : null;
 const focus=field?.id,start=field?.selectionStart,end=field?.selectionEnd;
 const direction=field?.selectionDirection;
 const tagField=field?.closest('.list-row .list-tag-field');
 const tagChoices=tagField?.querySelector('[data-tag-choices]:not([hidden])');
 const suggestions=tagChoices && [...tagChoices.childNodes];
 const restoreTagFocus=field?.matches('[data-open-tag-editor] [role="combobox"]') ? restoreOpenTagFocus(field) : null;
 const reviewLink=field?.matches('[data-list-review-card],[data-list-linked-card]') ? reviewLinkPlace(field) : null;
 const topLink=field?.matches('[data-top-band] .list-top-link') ? field.getAttribute('href') : null;
 const action=field?.matches('button[name="action"]') ? field.value : '';
 const copyCommand=field?.matches('.list-command [data-copy-code]');
 const focusedRow=action || copyCommand || field?.matches('.list-toggle') ? recordFromDetail(field) : null;
 const copyInDetail=copyCommand && recordDetails(focusedRow)?.contains(field);
 recordDetails(tableView.openItem)?.querySelector('[data-feedback-form]')?.retainDraft?.();
 tableView.holdLog();
 const footer=content.querySelector('[data-list-counts-url]'),nextFooter=fresh.querySelector('[data-list-counts-url]');
 if(footer && nextFooter && !nextFooter.childNodes.length)
  nextFooter.replaceChildren(...footer.childNodes);
 for(const picture of content.querySelectorAll('img[data-keep-src]')){
  const next=fresh.querySelector('img[data-keep-src="'+CSS.escape(picture.dataset.keepSrc)+'"]');
  for(const name of ['src','srcset']) next?.setAttribute(name,picture.getAttribute(name));
 }
 restoreEvidenceDetails(fresh);
 keepOpenLogs(fresh);
 keepClosedRows(fresh);
 const key=tableView.openItem?.dataset.key;
 const nextItem=key && rowIn(fresh,key);
 if(nextItem && !recordDetails(nextItem).firstElementChild){
  const item=tableView.openItem;
  nextItem.dataset.detailRevision=item.dataset.detailRevision;
  if(recordDetails(item).querySelector('[data-list-item-content]'))
   nextItem.dataset.listCardVersion=item.dataset.listCardVersion;
 }
 if(nextItem) restoreLinkedChanges(recordDetails(nextItem),openLinkedChanges(recordDetails(tableView.openItem)));
 if(key && !nextItem) tableView.closeCard(key);
 const deferred=retainOpenStudioQuestion(tableView.openItem,nextItem);
 moveTagDraft(key,nextItem?.dataset.key);
 // Keep the caret open when the refresh first measures the new header.
 if(nextItem && recordIsOpen(tableView.openItem)) nextItem.querySelector('.list-toggle').setAttribute('aria-expanded','true');
 const links=!deferred && nextItem && !nextItem.dataset.listReviewVersion &&
  recordDetails(nextItem).querySelector('[data-list-review-links]');
 const overlayDetail=recordDetails(overlaySnapshot)?.innerHTML;
 const overlayTop=overlaySnapshot?.querySelector('.list-top-mark');
 // Keep the title, status, and actions that the page frame observes.
 const top=content.querySelector('.page-top'),nextTop=fresh.querySelector('.page-top');
 const controls=top.querySelector('[data-page-top-controls]');
 const tabScroll=controls.scrollTop;
 controls.replaceChildren(...nextTop.querySelector('[data-page-top-controls]').childNodes);
 nextTop.replaceWith(top);
 const newTagInput=retainTagEditor(tagField,fresh);
 content.replaceWith(fresh);content=fresh;
 closedKeys=new Set(closedFilterRows(content).map(row=>row.key));
 const closedRows=new Set([...content.querySelectorAll('[data-list-item][data-state="Closed"]')]
  .map(row=>row.dataset.itemId));
 for(const [id,signed] of listSignatures){
  if(signed.edit && (closedRows.has(id) || closedKeys.has(resolveListKey(content,signed.keeper+'/'+signed.id))))
   listSignatures.delete(id);
 }
 closedPending=pendingClosedRows(content);
 bindListControls();tableView.replace();
 controls.scrollTop=tabScroll;
 for(const key of clearsAwaitingSnapshot){
  clearsAwaitingSnapshot.delete(key);
  releaseClearForm(rowIn(content,key));
  if(activeListCard?.item?.dataset.key===key) releaseClearForm(activeListCard.item);
 }
 if(overlaySnapshot && activeListCard?.item){
  const {item,view}=activeListCard;
  syncPriorityRows([item],overlayTop ? item.dataset.number : null);
  const revision=overlaySnapshot.dataset.detailRevision;
  if(overlayDetail && (item.dataset.detailRevision!==revision || item.dataset.key!==overlaySnapshot.dataset.key)){
   const detail=recordDetails(item);
   const restoreFocus=detail.contains(document.activeElement) ? restoreFocusAfterRefresh() : null;
   detail.querySelector('[data-feedback-form]')?.retainDraft?.();
   item.dataset.listCardVersion=overlaySnapshot.dataset.listCardVersion;
   const render=renderListDetail(revision,overlayDetail,{view});
   view.presentItemRevision(item,revision,(row,body)=>
    installOverlaySnapshot(row,overlaySnapshot,view,()=>render(row,body)));
   restoreFocus?.();
  }
 }
 if(overlaySnapshot===null) closeListCard({resume:false});
 const openItem=tableView.openItem;
 if(links && openItem?.dataset.key===resolveListKey(content,key)) presentReviewLinks(openItem,links);
 tableView.restoreLog();
 if(tagChoices?.hidden && tagField.getClientRects().length){
  tagChoices.replaceChildren(...suggestions);
  tagChoices.hidden=false;
 }
 const nextField=newTagInput ?? (field?.isConnected ? field : focus && document.getElementById(focus));
 if(restoreTagFocus) restoreTagFocus(openItem);
 else if(nextField){
  nextField.focus({preventScroll:true});
  if(typeof nextField.setSelectionRange==='function' && typeof start==='number' && typeof end==='number')
   nextField.setSelectionRange(start,end,direction);
 }
 if(reviewLink && !field?.isConnected) restoreReviewLink(reviewLink);
 if(topLink && !field.isConnected){
  const link=content.querySelector('.list-top-link[href="'+CSS.escape(topLink)+'"]');
  (link?.getClientRects().length ? link : content.querySelector('#list-search')).focus({preventScroll:true});
 }
 if(focusedRow && !field?.isConnected){
  const match=rowIn(content,focusedRow.dataset.key);
  const row=match && !match.hidden ? match : null;
  const scope=copyInDetail ? recordDetails(row) : row?.querySelector('[data-label="Next step"]');
  const button=copyCommand ? scope?.querySelector('.list-command [data-copy-code]') :
   action && recordDetails(row)?.querySelector('button[name="action"][value="'+CSS.escape(action)+'"]:enabled');
  (button || row?.querySelector('.list-toggle') || content.querySelector('#list-search')).focus({preventScroll:true});
 }
 watchClosedRowsEnd();
}
const reviewDialog=document.querySelector('[data-list-review-dialog]');
const listOverlay=reviewDialog.querySelector('[data-list-linked-overlay]');
const reviewTitle=reviewDialog.querySelector('#list-review-title'),reviewClose=reviewDialog.querySelector('[data-close]');
const reviewPagePath=''' + json.dumps(review_page.PAGE_PATH) + r''';
// The Studio source serves the card even after the answer moves to the List.
const studioCardSource=''' + json.dumps(review_page.ReviewBodyView.STUDIO_QUESTION.value) + r''';
const reviewMotion=createCardMotion(()=>content);
const listHost=window.frameElement?.matches('iframe[data-console-page="list"],iframe[data-console-page="studio"]')
 ? window.frameElement : null;
let activeReview,activeListCard,refreshingReview=false;
const savedReviews=new Set(),returnedReviews=[],linkedReviewDrafts=inlineHost?.itemReviewDrafts ?? new Map();
const latestListRequests=new Map();
function showListReadFailure(notice,draft){
 if(!draft?.listRead || latestListRequests.get(draft.request.key)!==draft.request) return;
 showActionFailure(notice,draft.filedBug ? saveFailureMessage : draft.message);
 showSaveBug(notice,draft.filedBug);
}
const linkedReviewSaveReports=createReviewSaveReports(linkedReviewDrafts,listRequestSignal,(key,draft,result)=>{
 if(draft.listRead){draft.settle(result);return;}
 for(const frame of reviewDialog.querySelectorAll('iframe')) frame.reviewDraft?.settled(key,draft,result);
});
addEventListener('online',()=>void linkedReviewSaveReports.flush());
const reviewRefreshError=document.querySelector('[data-review-refresh-error]');
const syncReviewOpen=trackDialogRoot(reviewDialog,'data-list-review-open');
const syncReviewFullscreen=trackDialogRoot(reviewDialog,'data-list-review-fullscreen',
 '[open][data-fullscreen]',['open','data-fullscreen']);
function showListReviewDialog(){
 reviewDialog.showModal();
 syncReviewOpen();syncReviewFullscreen();
}
function closeListReviewDialog(){
 reviewDialog.close();
 syncReviewOpen();syncReviewFullscreen();
}
function fitReviewDialog(){
 const phone=(listHost?.ownerDocument.defaultView || window).matchMedia(''' + json.dumps(console.PHONE_QUERY) + r''');
 const style=listHost?.ownerDocument.createElement('style');
 if(style){
  style.textContent='.frame-area > iframe[data-list-review-fullscreen]{position:fixed;inset:0;width:100vw;height:100dvh;z-index:9}';
  listHost.ownerDocument.head.append(style);
 }
 const fit=()=>{
  reviewDialog.toggleAttribute('data-fullscreen',phone.matches);
  syncReviewFullscreen();
  listHost?.toggleAttribute('data-list-review-fullscreen',phone.matches);
 };
 phone.addEventListener('change',fit);fit();
 return ()=>{
  phone.removeEventListener('change',fit);style?.remove();
  reviewDialog.removeAttribute('data-fullscreen');listHost?.removeAttribute('data-list-review-fullscreen');
 };
}
function reviewLinkPlace(link){
 const row=recordFromDetail(link),href=link.getAttribute('href');
 const selector='a[href="'+CSS.escape(href)+'"]';
 const detail=recordDetails(row).contains(link),scope=detail ? recordDetails(row) : row;
 return {key:row.dataset.key,selector,detail,position:[...scope.querySelectorAll(selector)].indexOf(link)};
}
function restoreReviewLink({key,selector,detail,position},reveal=false){
 const findRow=()=>{
  const row=rowIn(content,key);
  return row && !row.hidden ? row : null;
 };
 const visibleLink=row=>{
  const scope=detail ? recordDetails(row) : row;
  const link=scope?.querySelectorAll(selector)[position];
  return link?.getClientRects().length ? link : null;
 };
 const focus=target=>{
  target.focus({preventScroll:true});
  if(reveal) target.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});
 };
 const row=findRow(),link=visibleLink(row);
 const target=link || row?.querySelector('.list-toggle') || content.querySelector('#list-search');
 focus(target);
 if(!link && row?.hasAttribute('data-list-review-version') && listCounts){
  void listCounts.then(()=>{
   if(!activeReview && listOwnsFocus() && document.activeElement===target){
    const link=visibleLink(findRow());
    if(link) focus(link);
   }
  });
 }
}
function showReviewCard(card){
 activeReview=card;
 card.frame.hidden=false;
 card.scrollTop=scrollY;
 card.rowTop=visibleRecordRow(rowIn(content,card.link.key))?.getBoundingClientRect().top;
 reviewTitle.textContent=card.title;
 card.frame.reviewDraft?.reveal();
 card.restoreHost=fitReviewDialog();
 reviewClose.disabled=card.frame.hasAttribute('data-saving');
 showListReviewDialog();
 if(card.frame.hasAttribute('data-focus-review-draft')){
  card.frame.removeAttribute('data-focus-review-draft');
  card.frame.contentDocument?.querySelector('[data-review-form] textarea[name="feedback"]')?.focus();
 }
}
function hideReviewCard(card){
 if(activeReview!==card) return;
 card.frame.reviewDraft?.hide(reviewRefreshError);
 activeReview=null;
 closeListReviewDialog();
 card.restoreHost();
 card.frame.hidden=true;
 if(!listHost?.hidden && document.visibilityState==='visible'){
  const currentTop=visibleRecordRow(rowIn(content,card.link.key))?.getBoundingClientRect().top;
  const top=currentTop===undefined || card.rowTop===undefined ? card.scrollTop : scrollY+currentTop-card.rowTop;
  scrollTo({top,behavior:'instant'});
  restoreReviewLink(card.link,true);
 }
}
function reopenReturnedReview(){
 if(!activeReview && !activeListCard && returnedReviews.length) showReviewCard(returnedReviews.shift());
}
function listEditorOpen(scope=document){
 return Boolean(scope.querySelector(':is([data-title-editor],[data-description-editor]):not([hidden])'));
}
function listItemHasWork(){
 return Boolean(saving || undoItems.size || linkedReviewDrafts.size ||
  inlineHost?.hasAttribute('data-repair-delivery-pending') ||
  reviewDialog.querySelector('iframe[data-saving]') || listEditorOpen() || pageHoldsInput());
}
function publishListItemClosed(view){
 if(view===tableView) inlineHost?.dispatchEvent(new Event('list-item-closed'));
}
function publishListItemIdle(){
 if(inlineHost?.hidden && !listItemHasWork()) inlineHost.dispatchEvent(new Event('list-item-idle'));
}
function closeReviewCard(){
 const card=activeReview;
 if(!card || card.frame.hasAttribute('data-saving')) return;
 reviewMotion.finish();
 hideReviewCard(card);
 card.frame.reviewDraft?.release();
 card.frame.remove();
 reviewClose.disabled=false;
 reopenReturnedReview();
}
async function refreshSavedReview(){
 if(saving || refreshingReview || !savedReviews.size) return;
 const cards=[...savedReviews];
 refreshingReview=true;
 const version=listSaveVersion;
 await pageRefresh.refresh(true);
 if(cards.some(card=>rowIn(content,card.link.key)?.hasAttribute('data-list-review-version'))) await listCounts;
 refreshingReview=false;
 if(version!==listSaveVersion){
  void refreshSavedReview();
  return;
 }
 for(const card of cards){
  savedReviews.delete(card);
  if(activeReview===card) void reviewMotion.switchCard(card.frame,null,()=>{if(activeReview===card) closeReviewCard();});
  else card.frame.remove();
 }
 void refreshSavedReview();
}
if(listHost) new MutationObserver(()=>{
 if(!listHost.hidden) return;
 if(!activeReview?.frame.reviewDraft?.hasDraft()) closeReviewCard();
}).observe(listHost,{attributes:true,attributeFilter:['hidden']});
bindConsoleDialog(reviewDialog,()=>{
 if(activeListCard) closeListCard();
 else closeReviewCard();
});
reviewDialog.addEventListener('keydown',event=>{
 if(activeListCard && event.key==='Escape' && !event.target.closest('[data-title-editor],[data-description-editor]')){
  event.preventDefault();
  closeListCard();
 }
},true);

function closeListCard({resume=true}={}){
 const card=activeListCard;
 if(!card) return;
 activeListCard=null;
 closeListReviewDialog();
 card.restoreHost();
 listOverlay.hidden=true;
 listOverlay.replaceChildren();
 placeUndoNotices();
 scrollTo({top:card.scrollTop,behavior:'instant'});
 restoreReviewLink(card.link);
 if(resume){
  reopenReturnedReview();
  refreshAfterListSave(false);
 }
}

const linkedListDetails=new WeakMap();
function listOverlayView(item,source){
 let request,actionMessage='';
 const current=()=>activeListCard?.item===item;
 const notice=message=>{
  actionMessage=message;
  const detail=recordDetails(item);
  const status=detail.querySelector('[data-feedback-form] [data-send-status]') ?? detail.querySelector('[data-send-status]');
  if(status) showActionFailure(status,message);
 };
 const update=change=>{
  change(item,recordDetails(item));
  nameOverlayFields(item);
 };
 return {
  get openItem(){return current() ? item : null;},
  openSession:item,
  retainLoadedDetail:(version,revision,text)=>linkedListDetails.set(source,{version,revision,text}),
  opened:new Set([item.dataset.key]),
  canSubmit:(form,key)=>current() && key===item.dataset.key && recordDetails(item).contains(form),
  rowFading:()=>false,
  actionNotice:()=>actionMessage,
  preserveRecordRowTop:change=>change(),
  updateItemDetail:(_item,change)=>update((_row,detail)=>change(detail)),
  presentItemRevision:(_item,_revision,render)=>{if(current()) update(render);},
  installOwnItemResult:(saved,_revision,render)=>{if(current() && request===saved) update(render);},
  startItemRequest:key=>(request={key}),
  currentItemRequest:saved=>current() && request===saved,
  startAction:()=>notice(''),
  showActionResult:(_item,_submission,_label,result)=>{if(current()) notice(result.message);},
  savedItemError:()=>notice('Saved; the item could not refresh.'),
  closeCard:()=>{if(current()) closeListCard();},
  applyAction:()=>{},
  releaseLink:()=>{},
  openCard:()=>{},
  startDeliveryWindow:()=>{},
  deliveryRequest:()=>null,
  settled:()=>Promise.resolve(),
  rowSettled:()=>Promise.resolve(),
  showDraftCopy:()=>{},
 };
}

function nameOverlayFields(item){
 const ids=new Map();
 for(const field of item.querySelectorAll('[id]')){
  if(field.id.startsWith('linked-overlay-')) continue;
  const id='linked-overlay-'+field.id;
  ids.set(field.id,id);field.id=id;
 }
 for(const field of item.querySelectorAll('[for],[list],[aria-controls],[aria-describedby],[aria-labelledby]')){
  for(const attr of ['for','list','aria-controls','aria-describedby','aria-labelledby']){
   const value=field.getAttribute(attr);
   if(value) field.setAttribute(attr,value.split(' ').map(id=>ids.get(id) ?? id).join(' '));
  }
 }
}

async function readListRow(key,signal=listRequestSignal()){
 const query=new URLSearchParams({item:key,detail:'row'});
 const signatureRevision=++listSignatureRevision;
 const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal});
 if(response.status===404) return null;
 if(!response.ok) throw new Error('The List item is unavailable.');
 const page=new DOMParser().parseFromString(await response.text(),'text/html');
 const list=page.querySelector('[data-list]');
 if(!list) throw new Error('The page has no list.');
 stampListSignatures(list,signatureRevision);
 decodeListKeys(list);
 return rowIn(list,key);
}

async function showListCard(link,key){
 let source=rowIn(content,key),unavailable=false;
 if(!activeListCard){
  if(activeReview) return;
  pageRefresh.abandon();
  activeListCard={link:reviewLinkPlace(link),scrollTop:scrollY,restoreHost:fitReviewDialog()};
 }
 const card=activeListCard;
 listOverlay.hidden=false;
 listOverlay.replaceChildren();
 listOverlay.scrollTop=0;
 card.item=null;
 card.view=null;
 reviewTitle.textContent=link.textContent;
 reviewClose.disabled=false;
 if(!reviewDialog.open) showListReviewDialog();
 reviewClose.focus({preventScroll:true});
 if(!source && inlineHost){
  const status=document.createElement('p');
  status.role='status';
  status.textContent='Loading the item…';
  listOverlay.append(status);
  try{source=await readListRow(key);}catch(_){unavailable=true;}
  if(activeListCard!==card || !status.isConnected) return;
  status.remove();
 }
 if(source){
  const item=source.cloneNode(true),detail=recordDetails(item);
  const openDetails=source.openDetails;
  if(openDetails) detail.replaceChildren(...[...openDetails.childNodes].map(node=>node.cloneNode(true)));
  if(!detail.querySelector('[data-list-item-content]')){
   const cached=linkedListDetails.get(source);
   if(cached?.version===source.dataset.listCardVersion){
    detail.innerHTML=cached.text;
    item.dataset.detailRevision=cached.revision;
   }else detail.replaceChildren();
  }
  const fallback=detail.querySelector('[data-studio-question-card]');
  if(fallback?.dataset.loaded==='loading') delete fallback.dataset.loaded;
  item.hidden=false;
  mountTitleControls(item);
  resetTitleEditor(item.querySelector('[data-title-editor]'));
  nameOverlayFields(item);
  item.querySelector('[data-detail]').hidden=false;
  item.querySelector('.list-row').classList.add('open');
  const toggle=item.querySelector('.list-toggle');
  setListRowToggle(toggle,true,'Hide item '+item.dataset.number);
  toggle.addEventListener('click',()=>closeListCard());
  const table=document.createElement('table');
  table.setAttribute('aria-label',link.textContent);
  table.append(source.closest('table').querySelector('colgroup').cloneNode(true),item);
  for(const name of ['--list-owner-width','--list-log-max-height'])
   listOverlay.style.setProperty(name,content.style.getPropertyValue(name));
  listOverlay.append(table);
  card.item=item;
  card.view=listOverlayView(item,source);
  mountOpenTagEditor(item);
  installListDetail(item,card.view);
  const question=fallback?.querySelector('[data-review-form]');
  if(fallback?.dataset.loaded==='ready' && question) bindStudioQuestion(item,fallback,question,card.view);
 }else{
  const notice=document.createElement('p');
  notice.role='status';
  const number=key.match(/\/L([1-9]\d*)$/)?.[1];
  notice.textContent=!unavailable && number ? 'Item #'+number+' is not on the List' : 'The List item is unavailable.';
  listOverlay.append(notice);
 }
 placeUndoNotices();
}
function studioReviewCard(link,row){
 const marked=link.hasAttribute('data-list-review-card');
 if((!marked && !row.dataset.listReviewKeys) || !URL.canParse(link.href)) return;
 let url=new URL(link.href);
 if(url.origin!==location.origin) return;
 if(!marked && url.searchParams.get('page')==='review' &&
    /^\/console(?:\/(?:console\.html|index\.html)?)?$/.test(url.pathname)){
  const place=url.searchParams.get('at.review');
  if(!place || !URL.canParse(place,url)) return;
  url=new URL(place,url);
 }
 if(url.origin!==location.origin || url.pathname.replace(/\.html$/,'')!==reviewPagePath.replace(/\.html$/,'')) return;
 const fragment=new URLSearchParams(url.hash.slice(1));
 const key=url.searchParams.get('jump') || url.searchParams.get('item') || url.searchParams.get('body') ||
    fragment.get('jump') || fragment.get('item');
 if(!key || (!marked && !JSON.parse(row.dataset.listReviewKeys).includes(key))) return;
 return new URL(reviewPagePath+'?'+new URLSearchParams({body:key,view:'card',from:studioCardSource}),location.href).href;
}
const titleSaves=new Set();
function setTitleText(title,text){
 const pencil=title.closest('[data-title-line]')?.querySelector('[data-edit-title]');
 if(!pencil){title.textContent=text;return;}
 const lastWord=text.match(/\S+\s*$/)?.index ?? 0;
 const tail=document.createElement('span');
 tail.dataset.titleTail='';
 tail.append(text.slice(lastWord),pencil);
 title.replaceChildren(text.slice(0,lastWord),tail);
}
function mountTitleControls(item){
 if(!item || item.dataset.state==='Closed') return;
 const cell=item.querySelector('[data-label="Item"]');
 if(cell.querySelector('[data-title-controls]')) return;
 const template=document.querySelector('[data-list-title-template]');
 const controls=template.content.firstElementChild.cloneNode(true);
 const pencil=controls.querySelector('[data-edit-title]');
 pencil.id=item.querySelector('.list-toggle').id.replace('list-toggle-','edit-title-');
 const title=cell.querySelector('strong');
 title.before(controls);
 controls.querySelector('[data-title-line]').prepend(title);
 setTitleText(title,title.textContent);
}
function unmountTitleControls(item){
 const controls=item.querySelector('[data-title-controls]');
 if(!controls) return;
 const title=controls.querySelector('strong');
 title.textContent=title.textContent;
 controls.replaceWith(title);
}
function resetTitleEditor(form,focus=false){
 if(!form || form.hidden) return;
 form.hidden=true;
 const line=form.previousElementSibling;
 line.hidden=false;
 form.nextElementSibling.hidden=true;
 if(focus) line.querySelector('[data-edit-title]').focus({preventScroll:true});
}
// The title box reaches left over the cells after # while they share its line; stacked phone cells do not.
function reachTitleEditor(form){
 const cell=form.closest('[data-label="Item"]'),start=cell?.parentElement.querySelector('[data-label="#"]')?.nextElementSibling;
 const from=start?.getBoundingClientRect(),to=cell?.getBoundingClientRect();
 const reach=from && start!==cell && Math.abs(from.top-to.top)<1 ? Math.max(0,to.left-from.left) : 0;
 form.style.setProperty('--title-reach',reach+'px');
}
addEventListener('resize',()=>document.querySelectorAll('[data-title-editor]:not([hidden])').forEach(reachTitleEditor));
function showTitleEditor(button){
 const item=recordFromDetail(button),line=button.closest('[data-title-line]');
 if(!recordIsOpen(item) || titleSaves.has(item.dataset.key)) return;
 const form=line.nextElementSibling,input=form.elements.title;
 form.onclick=event=>{
  event.stopPropagation();
  if(event.target.closest('[data-cancel-title]')){
   resetTitleEditor(form,true);
   refreshAfterListSave(false);
  }
 };
 input.value=line.querySelector('strong').textContent;
 line.hidden=true;
 form.hidden=false;
 reachTitleEditor(form);
 pageRefresh.abandon();
 // The cursor starts after the title with no selection, so the first drag in the box selects text.
 input.focus({preventScroll:true});
 input.setSelectionRange(input.value.length,input.value.length);
}
function showListTitle(key,title,titleSort){
 const row=rowIn(content,key),overlay=activeListCard?.item;
 keepRowBelowHeader(()=>{
  for(const item of [row,overlay?.dataset.key===key ? overlay : null]){
   if(!item) continue;
   setTitleText(item.querySelector('[data-label="Item"] strong'),title);
   item.dataset.title=normalizeWords(title);
   const sort=JSON.parse(item.dataset.sortValues);
   sort[3]=titleSort;item.dataset.sortValues=JSON.stringify(sort);
  }
  if(overlay?.dataset.key===key) reviewTitle.textContent='#'+overlay.dataset.number+' '+title;
 });
}
async function saveListTitle(key,itemId,before,title){
 if(titleSaves.has(key)) return null;
 const {item,view}=activeListCard ?? {};
 titleSaves.add(key);
 startListSave();
 let saved=false;
 try{
  const signed=await listEditFields(key,itemId);
  const body=new URLSearchParams({...signed,action:'edit-title',words:JSON.stringify([before,title]),until:''});
  const result=await postListEdit(body,'The title could not be saved.',reason=>
   item?.dataset.key===key ? refreshRefusedListOverlay(item,view,{reason}) : undefined);
  if(typeof result.title!=='string' || typeof result.title_sort!=='string')
   throw new Error('The saved title could not be read.');
  saved=true;
  showListTitle(key,result.title,result.title_sort);
  return result.title;
 }finally{
  titleSaves.delete(key);
  saving--;
  refreshAfterListSave(saved);
 }
}
async function submitTitleEditor(form){
 const item=recordFromDetail(form),key=item.dataset.key,input=form.elements.title;
 const itemId=item.dataset.itemId;
 const before=item.querySelector('[data-label="Item"] strong').textContent,title=input.value.trim();
 if(titleSaves.has(key) || !recordIsOpen(item)) return;
 const error=form.nextElementSibling;
 if(!title){error.textContent='Enter a title.';error.hidden=false;input.focus();return;}
 if(before===title){resetTitleEditor(form,true);refreshAfterListSave(false);return;}
 error.hidden=true;
 for(const control of form.elements) control.disabled=true;
 try{
  const saved=await saveListTitle(key,itemId,before,title);
  resetTitleEditor(form,true);
  tableView.apply();
  if(saved===title) offerListUndo({key,fixed:true,text:'Title changed.',ariaLabel:'Undo title change',
   restore:async()=>{
    try{
     const restored=await saveListTitle(key,itemId,title,before);
     tableView.apply();
     return restored===before;
    }catch{return false;}
   },failure:'Could not restore the title.'});
 }catch(reason){
  error.textContent=reason.message;error.hidden=false;
 }finally{
  for(const control of form.elements) control.disabled=false;
  if(!form.hidden && item.isConnected && !item.hidden) input.focus({preventScroll:true});
 }
}
document.addEventListener('submit',event=>{
 if(!event.target.matches('[data-title-editor]')) return;
 event.preventDefault();
 if(!hiddenListControl(event.target)) void submitTitleEditor(event.target);
});
// The work item menu opens from its button and closes on a choice, Escape or a click outside it.
function setWorkItemMenu(menu,open){
 const toggle=menu.querySelector('[data-work-item-toggle]');
 toggle.setAttribute('aria-expanded',String(open));
 menu.querySelector('[role=menu]').hidden=!open;
}
document.addEventListener('click',event=>{
 const target=event.target instanceof Element ? event.target : null;
 const toggle=target?.closest('[data-work-item-toggle]');
 for(const menu of document.querySelectorAll('[data-work-item-menu]'))
  if(!toggle || !menu.contains(toggle)) setWorkItemMenu(menu,false);
 if(toggle){
  const menu=toggle.closest('[data-work-item-menu]');
  setWorkItemMenu(menu,toggle.getAttribute('aria-expanded')!=='true');
 }
});
// The capture phase runs before the card's Escape handler, so Escape closes only the menu.
document.addEventListener('keydown',event=>{
 const menu=event.target instanceof Element && event.target.closest('[data-work-item-menu]');
 if(!menu || event.key!=='Escape' || menu.querySelector('[role=menu]').hidden) return;
 event.preventDefault();
 setWorkItemMenu(menu,false);
 menu.querySelector('[data-work-item-toggle]').focus();
},true);
document.addEventListener('keydown',event=>{
 const form=event.target.closest('[data-title-editor]');
 if(!form || event.key!=='Escape' || event.isComposing || form.hidden) return;
 event.preventDefault();
 if(!form.elements.title.disabled){resetTitleEditor(form,true);refreshAfterListSave(false);}
});

const descriptionSaves=new Set();
function showDescriptionEditor(button){
 const section=button.closest('[data-description]'),form=section.querySelector('[data-description-editor]');
 form.elements.description.value=section.dataset.description;
 section.querySelector('[data-description-text]').hidden=true;
 button.hidden=true;form.hidden=false;
 form.elements.description.focus();
}
function resetDescriptionEditor(form,focus=false){
 if(!form || form.hidden) return;
 const section=form.closest('[data-description]'),button=section.querySelector('[data-edit-description]');
 form.hidden=true;button.hidden=false;
 section.querySelector('[data-description-text]').hidden=false;
 section.querySelector('[data-description-error]').hidden=true;
 if(focus) button.focus({preventScroll:true});
}
async function submitDescriptionEditor(form){
 const section=form.closest('[data-description]'),item=recordFromDetail(form),key=item.dataset.key;
 const error=section.querySelector('[data-description-error]'),input=form.elements.description;
 const before=section.dataset.description,words=input.value.trim();
 if(descriptionSaves.has(key) || !recordIsOpen(item)) return;
 if(!words){error.textContent='Enter a description.';error.hidden=false;input.focus();return;}
 if(words===before){resetDescriptionEditor(form,true);refreshAfterListSave(false);return;}
 error.hidden=true;
 for(const control of form.elements) control.disabled=true;
 descriptionSaves.add(key);
 startListSave();
 let saved=false;
 try{
  const signed=await listEditFields(key,item.dataset.itemId);
  const body=new URLSearchParams({...signed,
   action:'edit-description',words:JSON.stringify([before,words]),until:''});
  const result=await postListEdit(body,'The description could not be saved.');
  if(typeof result.description!=='string' || typeof result.description_html!=='string')
   throw new Error('The saved description could not be read.');
  saved=true;
  section.dataset.description=result.description;
  section.querySelector('[data-description-text]').innerHTML=result.description_html;
  for(const control of form.elements) control.disabled=false;
  resetDescriptionEditor(form,true);
 }catch(reason){
  error.textContent=reason.message;error.hidden=false;
 }finally{
  descriptionSaves.delete(key);
  saving--;
  for(const control of form.elements) control.disabled=false;
  refreshAfterListSave(saved);
 }
}
document.addEventListener('submit',event=>{
 if(!event.target.matches('[data-description-editor]')) return;
 event.preventDefault();
 if(!hiddenListControl(event.target)) void submitDescriptionEditor(event.target);
});
document.addEventListener('click',event=>{
 const target=event.target instanceof Element ? event.target : null;
 const edit=target?.closest('[data-edit-description]');
 if(edit && event.button===0 && !hiddenListControl(edit)){showDescriptionEditor(edit);return;}
 const cancel=target?.closest('[data-cancel-description]');
 if(cancel && event.button===0){resetDescriptionEditor(cancel.closest('[data-description-editor]'),true);refreshAfterListSave(false);}
});
document.addEventListener('keydown',event=>{
 const form=event.target.closest?.('[data-description-editor]');
 if(!form || form.hidden || event.isComposing) return;
 if(event.key==='Enter' && (event.ctrlKey || event.metaKey)){event.preventDefault();form.requestSubmit();return;}
 if(event.key!=='Escape') return;
 event.preventDefault();
 if(!form.elements.description.disabled){resetDescriptionEditor(form,true);refreshAfterListSave(false);}
});

const linkedItemSaves=new Set();
async function postListEdit(body,failure,refused){
 const post=async()=>{
  const response=await fetch(actionPath,{method:'POST',body,signal:listRequestSignal()});
  return {response,result:await response.json()};
 };
 // The request receipt makes a retry safe when the reply is lost.
 const {response,result}=await post().catch(post);
 if(!response.ok){
  const reason=result.reason || failure;
  await refused?.(reason);
  throw new Error(reason);
 }
 return result;
}
async function saveLinkedItem(key,itemId,action,words,showError,unlink){
 if(linkedItemSaves.has(key)) return null;
 const view=activeListCard?.item?.dataset.key===key ? activeListCard.view : tableView;
 const reading=view.openItem?.dataset.key===key ? view.startItemRequest(key) : null;
 linkedItemSaves.add(key);
 startListSave();
 let saved=null;
 try{
  let signed;
  if(unlink) signed={...unlink,request:freshListRequest(unlink.request)};
  else{
   const item=await loadListSignatures(key,itemId);
   signed=listActionFields(item,item?.edit ? 'edit' : 'link');
  }
  const body=new URLSearchParams({...signed,action,words,until:''});
  const result=await postListEdit(body,'The link could not be saved.');
  if(typeof result.linked_items_html!=='string') throw new Error('The saved links could not be displayed.');
  saved=signed;
  if(reading && view.currentItemRequest(reading)) view.updateItemDetail(view.openItem,detail=>{
   detail.querySelector('[data-sequence]')?.remove();
   const current=detail.querySelector('[data-linked-items]');
   const template=document.createElement('template');template.innerHTML=result.linked_items_html;
   if(current) current.replaceWith(...template.content.childNodes);
   else detail.querySelector('.list-item-fields')?.after(template.content);
  });
 }catch(error){showError?.(error.message);}
 finally{
  linkedItemSaves.delete(key);
  saving--;
  refreshAfterListSave(Boolean(saved));
 }
 return saved;
}
/** Item 1084: the log is folded under the buttons; one click opens or folds it. */
const openLogs=new Set();
function showItemLog(button,open){
 const fold=button.nextElementSibling;
 if(!fold?.matches('.list-log-fold')) return;
 button.setAttribute('aria-expanded',String(open));
 fold.hidden=!open;
}
function toggleItemLog(button){
 const key=recordFromDetail(button)?.dataset.key,open=button.getAttribute('aria-expanded')!=='true';
 showItemLog(button,open);
 if(!key) return;
 if(open) openLogs.add(key); else openLogs.delete(key);
}
// A refresh or a save replaces the detail; an open log stays open.
function keepOpenLogs(root){
 for(const button of root.querySelectorAll('[data-log-toggle]')){
  const key=recordFromDetail(button)?.dataset.key;
  if(key && openLogs.has(key)) showItemLog(button,true);
 }
}
async function unlinkListItem(button){
 const item=recordFromDetail(button);
 const key=item?.dataset.key,section=button.closest('[data-linked-items]');
 if(!key || linkedItemSaves.has(key)) return;
 const list=section.querySelector('ul'),line=button.closest('li'),number=Number(button.dataset.unlinkItem);
 const itemId=item.dataset.itemId;
 const related=JSON.parse(list.dataset.relatedTo);
 const words=JSON.stringify(line.dataset.linkAfter==='true' ? [number,related,'after'] : [number,related]);
 const heading=section.querySelector('h3'),previous=heading.textContent,error=section.querySelector('[data-unlink-error]');
 const detail=section.closest('[data-detail]');
 const place=[...list.querySelectorAll(':scope>li:not([data-link-head],[data-link-add])')].indexOf(line);
 error.hidden=true;
 line.hidden=true;
 const remaining=list.querySelectorAll(':scope>li:not([hidden],[data-link-head],[data-link-add])');
 heading.textContent='Linked items · '+list.querySelectorAll('[data-linked-closed]:not([hidden])').length+
  ' of '+remaining.length+' closed';
 if(!remaining.length) section.hidden=true;
 const unlink=await saveLinkedItem(key,itemId,'unlink-item',words,message=>{
  line.hidden=false;section.hidden=false;heading.textContent=previous;
  error.textContent=message;error.hidden=false;
 });
 if(unlink) offerListUndo({key,fixed:true,text:'Unlinked #'+number+'.',ariaLabel:'Undo unlink of #'+number,
  restore:()=>saveLinkedItem(key,itemId,'undo-unlink-item',unlink.request,undefined,unlink),
  failure:'Could not restore #'+number+'.',row:unlinkedRowPlace(detail,place)});
}
/** Item 1090: the fading Undo line takes the place of the unlinked row in the new table. */
function unlinkedRowPlace(detail,place){
 const list=detail?.isConnected ? detail.querySelector('[data-linked-items] ul') : null;
 if(!list) return null;
 const row=document.createElement('li');row.className='link-undo';
 const rows=list.querySelectorAll(':scope>li:not([data-link-head])');
 list.insertBefore(row,rows[place] ?? list.querySelector(':scope>[data-link-add]'));
 return row;
}
/** Item 1089: show the page rows that match the typed number or words, without the item and its links. */
function showLinkMatches(input){
 const add=input.closest('[data-link-add]'),box=add.querySelector('[data-link-add-matches]');
 const words=input.value.trim().toLowerCase().replace(/^#/,'');
 const own=recordFromDetail(input)?.dataset.number;
 const table=add.closest('[data-linked-items]').querySelector('ul.link-table');
 const linked=new Set([...table.querySelectorAll('[data-unlink-item]')].map(button=>button.dataset.unlinkItem));
 const found=new Map();
 for(const row of words ? document.querySelectorAll('tbody[data-list-item]') : []){
  const number=row.dataset.number;
  if(!number || number===own || linked.has(number) || found.has(number)) continue;
  const title=row.querySelector('td[data-label="Item"] strong')?.textContent ?? '';
  if(number.startsWith(words) || title.toLowerCase().includes(words)) found.set(number,title);
  if(found.size===8) break;
 }
 box.replaceChildren(...[...found].map(([number,title],index)=>{
  const option=document.createElement('li'),mark=document.createElement('b');
  option.setAttribute('role','option');option.setAttribute('aria-selected',String(index===0));
  option.dataset.linkAddNumber=number;mark.textContent='#'+number;option.append(mark,title);
  return option;
 }));
 box.hidden=!found.size;
 input.setAttribute('aria-expanded',String(!box.hidden));
}
function hideLinkMatches(add){
 const box=add.querySelector('[data-link-add-matches]');
 box.hidden=true;box.replaceChildren();
 add.querySelector('[data-link-add-input]').setAttribute('aria-expanded','false');
}
function moveLinkMatch(add,step){
 const options=[...add.querySelectorAll('[data-link-add-number]')];
 if(!options.length) return;
 const current=options.findIndex(option=>option.getAttribute('aria-selected')==='true');
 const next=(current+step+options.length)%options.length;
 options.forEach((option,index)=>option.setAttribute('aria-selected',String(index===next)));
 options[next].scrollIntoView({block:'nearest'});
}
async function linkListItem(add,picked=null){
 const input=add.querySelector('[data-link-add-input]'),button=add.querySelector('[data-link-add-submit]');
 const chosen=picked ?? add.querySelector('[data-link-add-number][aria-selected="true"]');
 const typed=input.value.trim().replace(/^#/,'');
 const number=chosen ? Number(chosen.dataset.linkAddNumber) : (/^[0-9]+$/.test(typed) ? Number(typed) : 0);
 const section=add.closest('[data-linked-items]'),error=section.querySelector('[data-unlink-error]');
 if(!number){error.textContent='Type an item number or choose a match.';error.hidden=false;return;}
 const item=recordFromDetail(add),key=item?.dataset.key;
 if(!key || linkedItemSaves.has(key)) return;
 const order=add.querySelector('[data-link-add-order]').value;
 error.hidden=true;hideLinkMatches(add);button.disabled=true;
 const saved=await saveLinkedItem(key,item.dataset.itemId,'link-item',JSON.stringify([number,order]),message=>{
  error.textContent=message;error.hidden=false;
 });
 if(button.isConnected) button.disabled=false;
 if(saved && input.isConnected) input.value='';
}
document.addEventListener('input',event=>{
 const input=event.target instanceof Element && event.target.closest('[data-link-add-input]');
 if(input instanceof HTMLInputElement) showLinkMatches(input);
});
document.addEventListener('keydown',event=>{
 const input=event.target instanceof Element && event.target.closest('[data-link-add-input]');
 if(!(input instanceof HTMLInputElement)) return;
 const add=input.closest('[data-link-add]');
 if(event.key==='ArrowDown' || event.key==='ArrowUp'){event.preventDefault();moveLinkMatch(add,event.key==='ArrowDown' ? 1 : -1);}
 else if(event.key==='Enter'){event.preventDefault();void linkListItem(add);}
 else if(event.key==='Escape' && !add.querySelector('[data-link-add-matches]').hidden){event.preventDefault();event.stopPropagation();hideLinkMatches(add);}
});
document.addEventListener('mousedown',event=>{
 if(event.target instanceof Element && event.target.closest('[data-link-add-number]')) event.preventDefault();
});
document.addEventListener('focusout',event=>{
 const add=event.target instanceof Element && event.target.closest('[data-link-add]');
 if(add && !(event.relatedTarget instanceof Node && add.contains(event.relatedTarget))) hideLinkMatches(add);
});
async function orderLinkedItem(select){
 const item=recordFromDetail(select),line=select.closest('li');
 const key=item?.dataset.key,section=select.closest('[data-linked-items]');
 const previous=line.dataset.linkAfter==='true' ? 'after' : 'related';
 if(!key || linkedItemSaves.has(key)){select.value=previous;return;}
 const error=section.querySelector('[data-unlink-error]');
 const words=JSON.stringify([Number(select.dataset.linkOrder),select.value]);
 error.hidden=true;
 select.disabled=true;
 const saved=await saveLinkedItem(key,item.dataset.itemId,'link-order',words,message=>{
  select.value=previous;error.textContent=message;error.hidden=false;
 });
 if(select.isConnected) select.disabled=false;
 if(saved && select.isConnected) line.dataset.linkAfter=String(select.value==='after');
}
document.addEventListener('change',event=>{
 const select=event.target instanceof Element && event.target.closest('[data-link-order]');
 if(select instanceof HTMLSelectElement) void orderLinkedItem(select);
});
/** List 1126: the item starts a set time after the items before it are complete. */
async function saveStartDelay(line,hours){
 const item=recordFromDetail(line),key=item?.dataset.key,section=line.closest('[data-linked-items]');
 const shown=Number(line.dataset.startDelay),choice=line.querySelector('[data-start-delay-choice]');
 const custom=line.querySelector('[data-start-delay-custom]');
 const reset=()=>{
  const preset=[...choice.options].some(option=>option.value===String(shown));
  choice.value=preset ? String(shown) : 'custom';custom.hidden=preset;
 };
 if(!key || hours===shown){reset();return;}
 if(linkedItemSaves.has(key)){reset();return;}
 const error=section.querySelector('[data-unlink-error]');
 const controls=[...line.querySelectorAll('select,input')];
 error.hidden=true;
 for(const control of controls) control.disabled=true;
 const saved=await saveLinkedItem(key,item.dataset.itemId,'start-delay',JSON.stringify([shown,hours]),
  message=>{error.textContent=message;error.hidden=false;});
 if(!saved && line.isConnected){for(const control of controls) control.disabled=false;reset();}
}
document.addEventListener('change',event=>{
 const control=event.target instanceof Element && event.target.closest('[data-start-delay] :is(select,input)');
 if(!control) return;
 const line=control.closest('[data-start-delay]'),choice=line.querySelector('[data-start-delay-choice]');
 const custom=line.querySelector('[data-start-delay-custom]');
 if(control===choice){
  custom.hidden=choice.value!=='custom';
  if(choice.value==='custom') custom.querySelector('input').focus();
  else void saveStartDelay(line,Number(choice.value));
  return;
 }
 const count=Number(custom.querySelector('[data-start-delay-count]').value);
 const unit=Number(custom.querySelector('[data-start-delay-unit]').value);
 if(Number.isInteger(count) && count>0) void saveStartDelay(line,count*unit);
});
document.addEventListener('click',event=>{
 if(!(event.target instanceof Element) || !hiddenListControl(event.target)) return;
 event.preventDefault();
 event.stopPropagation();
},true);
document.addEventListener('click',event=>{
 const titleButton=event.target instanceof Element && event.target.closest('[data-edit-title]');
 if(titleButton && !event.defaultPrevented && event.button===0){showTitleEditor(titleButton);return;}
 const unlink=event.target instanceof Element && event.target.closest('[data-unlink-item]');
 if(unlink && !event.defaultPrevented && event.button===0){void unlinkListItem(unlink);return;}
 const linkAdd=event.target instanceof Element && event.target.closest('[data-link-add-submit],[data-link-add-number]');
 if(linkAdd && !event.defaultPrevented && event.button===0){
  void linkListItem(linkAdd.closest('[data-link-add]'),linkAdd.matches('[data-link-add-number]') ? linkAdd : null);return;
 }
 const logToggle=event.target instanceof Element && event.target.closest('[data-log-toggle]');
 if(logToggle && !event.defaultPrevented && event.button===0){toggleItemLog(logToggle);return;}
 const link=event.target instanceof Element && event.target.closest('a[href]');
 if(!link || event.defaultPrevented || event.button!==0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
 const row=recordFromDetail(link);
 if(!row) return;
 if(link.hasAttribute('data-list-linked-card')){
  const key=new URLSearchParams(link.hash.slice(1)).get('item');
  if(key){event.preventDefault();void showListCard(link,key);}
  return;
 }
 const href=studioReviewCard(link,row);
 if(!href) return;
 event.preventDefault();
 if(activeReview || [...reviewDialog.querySelectorAll('iframe[data-saving]')].some(frame=>frame.src===href)) return;
 const listCard=activeListCard;
 if(listCard) closeListCard({resume:false});
 const frame=document.createElement('iframe');
 frame.title='Review card';
 frame.linkedReviewDrafts=linkedReviewDrafts;
 frame.linkedReviewSaveReports=linkedReviewSaveReports;
 frame.src=href;
 const card={frame,link:listCard?.link ?? reviewLinkPlace(link),
  title:'Item '+row.dataset.number+' · '+row.querySelector('[data-label="Item"] strong').textContent};
 if(!listCard && !recordIsOpen(row)){
  const top=row.getBoundingClientRect().top;
  tableView.openCard(row.dataset.key);tableView.apply();
  scrollBy({top:row.getBoundingClientRect().top-top,behavior:'instant'});
 }
 activeReview=card;
 frame.addEventListener('load',()=>{
  const doc=frame.contentDocument;
  doc?.addEventListener('keydown',event=>{
   if(event.key==='Escape' && !event.defaultPrevented && activeReview===card){
    event.preventDefault();closeReviewCard();
   }
  });
 });
 frame.addEventListener('review-card-sending',()=>{
  hideReviewCard(card);
  reopenReturnedReview();
 });
 frame.addEventListener('review-card-busy',()=>{
  const busy=frame.hasAttribute('data-saving');
  if(activeReview===card) reviewClose.disabled=busy;
  else if(!busy){
   returnedReviews.push(card);
   reopenReturnedReview();
  }
 });
 frame.addEventListener('review-card-saved',event=>{
  if(activeReview===card) reviewClose.disabled=false;
  if(event.detail){
   reviewRefreshError.textContent=event.detail;
   reviewRefreshError.hidden=false;
  }
  reviewSaveVersion++;
  savedReviews.add(card);
  refreshAfterListSave(false);
 });
 frame.addEventListener('review-card-saved-with-draft',()=>{
  reviewSaveVersion++;
  refreshAfterListSave(true);
 });
 reviewDialog.append(frame);
 showReviewCard(card);
});
tableView.place();
tableView.bind();bindListControls();tableView.apply(true);
if(inlineHost){
 document.listItemHasWork=listItemHasWork;
 new MutationObserver(publishListItemIdle).observe(reviewDialog,{
  subtree:true,childList:true,attributes:true,attributeFilter:['data-saving'],
 });
}
content.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || event.defaultPrevented || event.isComposing || event.target.closest('[data-title-editor],[data-description-editor]') ||
    document.querySelector('dialog[open]') ||
    window.frameElement?.closest('dialog[open]')) return;
 const item=tableView.openItem;
 if(!item || item.hidden || recordFromDetail(event.target)!==item ||
    event.target.closest('[role="menu"],[role="listbox"],[popover]')) return;
 event.preventDefault();
 tableView.closeCard(item.dataset.key);
 tableView.apply();
 publishListItemClosed(tableView);
});
addEventListener('popstate',tableView.restorePlace);
addEventListener('hashchange',tableView.restorePlace);
const pageRefresh=createPageRefresh(refresh,()=>content.dataset.refreshSeconds,undefined,
 studioStatus.dataset.studioEtag ? {...pageRefreshFacts(),answeredAt:Date.now()/1000} : undefined);
function refreshAfterNewItem(){
 listSaveVersion++;
 refreshAfterListSave(true);
}
document.addEventListener('review-item-saved',refreshAfterNewItem);
document.addEventListener('review-item-created',refreshAfterNewItem);
scheduleParkExpiry(pageRefreshFacts(),performance.getEntriesByType('navigation')[0]?.requestStart ?? 0);
void loadListCounts();
watchClosedRowsEnd();loadClosedRowsWhenShown();
''' + studio_page.ORG_SCRIPT + '''})();''')
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, STYLE, studio_page.STYLE, INLINE_ITEM_STYLE, DIALOGS, SCHEDULE_TEMPLATES, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)
