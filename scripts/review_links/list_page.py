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
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, tzinfo
from enum import Enum, StrEnum
from functools import cache, cached_property, partial
from itertools import chain
from pathlib import Path
from typing import Literal, NamedTuple, NotRequired, TypedDict, cast, override
from urllib.parse import SplitResult, parse_qs, parse_qsl, quote, unquote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from scripts.accounts import account_colors
from scripts.message import review_hold, send as message_send
from scripts.production.readiness import Ready, item_names
from scripts.production import investigation, issues, list_destination
from scripts.production import list_design, list_questions, list_records, list_settings, list_workflows, owner_work, unrouted_alert, workflow
from scripts.review_links import unapplied_saves
from scripts.review_links import console_paths
from scripts.lib import conf, file_lock
from scripts.lib.file_lock import exclusive
from scripts.lib.user_zone import user_zone
from scripts.production import list_exchange, new_item_answer, new_records, plan_approval, plan_press, plan_state, record_store
from scripts.production import change_reasons, change_record_alert, old_changes
from scripts.production import item_changes as change_store
from scripts.production import change_review, delivery_state, duty_alert, footer_counts, repeat_rule, staff, the_list, update_registration
from scripts.production.development_roles import is_test_kind
from scripts.production.list_records import short_list_time
from scripts.production.the_list import list_time
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.review_links import for_you, for_you_page, form_nonce, list_question_delivery, needs_me_items
from scripts.review_links.for_you_rows import ForYouRow, Requesters
from scripts.review_links import change_browser, change_page, console, console_theme, fuzzy_search, go_ledger
from scripts.review_links import former_owner, history_links, image_store, images, item_details, item_links, new_item_dialog, notice_alerts, page_frame, page_version, pasted_image
from scripts.review_links import question_path, record_table, review_actions, review_events, review_items, review_legacy, review_link, review_page
from scripts.review_links.review_page import linked_review_keys as linked_review_keys, review_detail_keys
from scripts.review_links import review_save_bug, review_submissions, save_outbox, search_fold, settings_page, staff_names, studio_page
from scripts.review_links import picture_links, plan_panel, question_record, schedule_controls, sequence_view, waiting_presses
from scripts.review_links.sequence_view import SequenceGroup
from scripts.review_links.review_actions import ListFeedbackDelivery as ListFeedbackDelivery
from scripts.review_links.sequence_unlinks import HeldSequenceUnlink, HeldSequenceUnlinks, SequenceUnlinkTarget
from scripts.statusline import rebuild_row

PAGE_PATH = page_frame.LIST_PAGE_PATH
STUDIO_CARD_PATH = review_actions.STUDIO_CARD_PATH
STUDIO_DETAIL_END = page_frame.STUDIO_DETAIL_END
COUNTS_QUERY = "counts=1"
REVIEW_UNAVAILABLE = "Linked review status unavailable"
REVIEWS_DONE = "Reviews done"
LINKS_QUERY = "linked-reviews=1"
COUNTS_AND_LINKS_QUERY = COUNTS_QUERY + "&" + LINKS_QUERY
CLOSED_REVIEWS_QUERY = "closed-reviews=1"
# The page reads the Closed rows after its first paint.
CLOSED_ROWS_QUERY = "closed-rows=1"
DELIVERED_SEEN_QUERY = "delivered-seen=1"
DELIVERED_SEEN_HEADER = "X-Delivered-Seen"
DELIVERED_SEEN_ATTRIBUTE = "data-delivered-seen"
DELIVERED_NEWS_SCOPE = "studio-delivered"
ROW_SEARCH_QUERY = "row-search=1"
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
    "closing_words": "Closing words", "needs_me_sentence": list_records.ItemMark.NEEDS_ME.value, "description": "Description",
    "item_type": "Type", "work_group": "Work group", "start_delay_hours": "Start",
    "marks": "Marks",
}
HEADERS = ("#", FIELD_LABELS["owner"], FIELD_LABELS["producer"], FIELD_LABELS["eta"], "Item",
           FIELD_LABELS["state"], FIELD_LABELS["next_step"])
RANK_HEADERS = (*HEADERS[:2], "Rank", *HEADERS[2:])
RELATIVE_REVIEW_URL = re.compile(r"(?m)^[ \t]*(/console/(?:review(?:\.html)?[?#]|studio/card\?|\?page=(?:review|studio)&)[^\s<>]+)[ \t]*$")


def has_item_link_text(text: str) -> bool:
    return '://' in text or '/console/' in text or has_picture_link_text(text)


def has_picture_link_text(text: str) -> bool:
    return (picture_links.PAGE_LINK in text or picture_links.CONSOLE_LINK in text
            or html.escape(picture_links.CONSOLE_LINK) in text)


def item_url_matches(text: str) -> Iterable[item_links.ItemUrlMatch]:
    http = item_links.http_item_url_matches(text)
    pictures = tuple(picture_links.relative_picture_links(text)) if has_picture_link_text(text) else ()
    reviews = tuple((match.start(1), match[1]) for match in RELATIVE_REVIEW_URL.finditer(text)) if '/console/' in text else ()
    if not pictures and not reviews:
        yield from http
        return
    relative = (item_links.ItemUrlMatch(start, url, urlsplit(url)) for start, url in (*pictures, *reviews))
    end = 0
    for link in sorted((*http, *relative), key=lambda match: match.start):
        if link.start >= end:
            yield link
            end = link.start + len(link.text)


def item_url_html(url: str, label: str, css: str = "item-url") -> str:
    return (f'<a class="{css}" href="{html.escape(url)}" target="_blank" rel="noopener">'
            + html.escape(label) + '</a>')


class StudioLink(NamedTuple):
    href: str
    review_key: str = ""


def studio_link(match: item_links.ItemUrlMatch) -> StudioLink:
    """Use the Studio card route on the host named by the saved link."""
    saved = route = match.address
    if saved.path.rstrip("/") in ("/console", "/console/console.html", "/console/index.html"):
        query = parse_qs(saved.query)
        if query.get("page") != ["review"] or not query.get("at.review"):
            return StudioLink(match.text)
        try:
            route = urlsplit(query["at.review"][0])
        except ValueError:
            return StudioLink(match.text)
        if route.netloc and (route.scheme, route.netloc) != (saved.scheme, saved.netloc):
            return StudioLink(match.text)
        if route.path == STUDIO_CARD_PATH:
            card = urlsplit(console_paths.console_place_url("studio", route.path + "?" + route.query))
            return StudioLink(saved._replace(path=card.path, query=card.query, fragment="").geturl())
    if route.path.removesuffix(".html") != "/console/review":
        return StudioLink(match.text)
    query = parse_qs(route.query)
    fragment = parse_qs(route.fragment)
    for fields, field in ((query, "jump"), (query, "item"), (query, "body"), (fragment, "jump"), (fragment, "item"),
                          (fragment, "body")):
        key = fields.get(field)
        if key:
            if len(key) != 1:
                return StudioLink(match.text)
            if for_you.is_action_card(key[0]):
                return StudioLink(saved._replace(path="/console/", query=FOR_YOU_QUERY[1:], fragment="").geturl())
            if field != "body":
                from scripts.review_links import old_addresses

                # Keep the owner, filters and linked set for the server.
                kind = old_addresses.page_kind("review", old_addresses.place_fields(route.query, route.fragment))
                family = old_addresses.reference_family(key[0], kind)
                if family is not None and list_settings.is_moved(family):
                    return StudioLink(match.text)
            shown_id = field == "item" and fragment.get("item-kind", query.get("item-kind")) == ["id"]
            place = review_actions.studio_card_url(key[0], shown_id=shown_id)
            if field == "body" and query.get("view") == ["card"] and (copy := query.get("list-copy")):
                place += "&" + urlencode({"list-copy": copy[0]})
            card = urlsplit(console_paths.console_place_url("studio", place))
            href = saved._replace(path=card.path, query=card.query, fragment="").geturl()
            return StudioLink(href, "" if shown_id else key[0])
    return StudioLink(match.text)


def studio_review_href(match: item_links.ItemUrlMatch) -> str:
    return studio_link(match).href


def item_text_html(text: str, *, paragraphs: bool = False, review_labels: bool = False) -> str:
    """Escape the text and render web links, picture links and pasted pictures."""
    return pasted_image.render_words(
        text, lambda words: _item_words_html(words, paragraphs=paragraphs, review_labels=review_labels))


def _item_words_html(text: str, *, paragraphs: bool, review_labels: bool) -> str:
    render: Callable[[str], str] = html.escape
    if paragraphs:
        render = change_browser.question_paragraphs if "`" in text else change_browser.paragraph_text_html
    if not has_item_link_text(text):
        return render(text)
    links: dict[str, str] = {}
    parts: list[str] = []
    end = 0
    # Keep the URLs intact while the formatter reads paragraphs and inline markup.
    marker = "\0"
    while marker in text:
        marker += "\0"
    for match in item_url_matches(text):
        token = f"{marker}url{len(links)}{marker}"
        target = studio_link(match)
        label = "Review item" if review_labels and target.review_key else match.text
        links[token] = item_url_html(target.href, label)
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


ListChip = the_list.ListChip


# A Scheduled task waits for its start.
CHIP_BY_STATE = {
    list_records.ItemState.NEW: ListChip.NEW,
    # List 1103: a Queued item waits in its owner's queue; no one works on it yet.
    list_records.ItemState.QUEUED: ListChip.NEW,
    list_records.ItemState.WORKING: ListChip.WORKING,
    list_records.ItemState.ANSWERED: ListChip.DELIVERED,
    list_records.ItemState.SCHEDULED: ListChip.SCHEDULED,
    list_records.ItemState.DELIVERED: ListChip.DELIVERED,
    list_records.ItemState.CLOSED: ListChip.CLOSED,
}
CHIP_BY_MARK = {
    list_records.ItemMark.NEEDS_ME: ListChip.NEEDS_ME,
    list_records.ItemMark.BLOCKED: ListChip.BLOCKED,
    list_records.ItemMark.PAUSED: ListChip.PAUSED,
}
PRIMARY_MARK_BY_STATE = {list_records.ItemState.WORKING: list_records.ItemMark.PAUSED}
STATE_PILL_HIDING_MARKS = (list_records.ItemMark.BLOCKED, list_records.ItemMark.PAUSED)
# The Show row shows these chips for a question item only when they hold an item.
QUESTION_CHIPS = (ListChip.QUESTION, ListChip.ANSWERING)
# With Type Question, the Show row has only the chips that a question item can have.
QUESTION_TYPE_CHIPS = (ListChip.ALL, ListChip.QUESTION, ListChip.ANSWERING, ListChip.ANSWERED, ListChip.CLOSED,
                       ListChip.PARKED)
# The row pill of an open question item names its chip.
QUESTION_PILLS = {ListChip.QUESTION: "state-needs-me", ListChip.ANSWERING: "state-working",
                  ListChip.NEEDS_ME: "state-needs-me",
                  ListChip.ANSWERED: "state-answered", ListChip.PARKED: "state-closed", ListChip.CLOSED: "state-closed"}
# Old links can name a Show chip that the model removed.
RETIRED_SHOWS = {"questions": ListChip.NEEDS_ME, "answers": ListChip.ANSWERED,
                 "producer-answering": ListChip.WORKING, "waiting-answer": ListChip.WORKING,
                 "done": ListChip.CLOSED}

FILTER_FIELDS = {"type": "itemType", "show": "chip", "owner": "owner", "producer": "producer"}
FILTER_FACETS = record_table.filter_facets(FILTER_FIELDS)
STAFF_FILTERS = ("owner", "producer")
# The shared place script keeps its own fields, so the review page reads its type as before.
LIST_QUERY_FIELDS = (*record_table.LIST_QUERY_FIELDS, "type")
SEARCH_NUMBER_PREFIX = r"^#?l?(?=[0-9])"
SEARCH_FIELDS = {"number": SEARCH_NUMBER_PREFIX, "ownerName": "", "title": "", "state": "",
                 "marks": "", "parkingLabel": "", "requestWords": ""}
PARKED_SEARCH_LABEL = search_fold.fold("Parked")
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


def investigation_sources(item: list_records.ListItem) -> Iterator[tuple[staff.StaffId, str]]:
    for key in investigation.moved_keys(item):
        _, record_owner, number = key.split("/")
        report = investigation.investigation_report(item, key)
        match report.submission_scope.split("/"):
            case ["submission", "bug" | "investigation", recipient, _, _]:
                owner = recipient
            case _:
                owner = record_owner
        yield staff.StaffId(owner), number


def investigation_search(item: list_records.ListItem, members: staff.StaffSnapshot) -> str:
    """Keep each old number with its source owner, even on a shared item."""
    return "\n".join(normalize_search_text(members.page_name(owner) + "/" + number)
                     for owner, number in investigation_sources(item))


def matches_investigation(sources: str, search: str) -> bool:
    for source in sources.splitlines():
        owner, _, number = source.rpartition("/")
        if search in (number, owner, source, owner + " " + number, number + " " + owner):
            return True
    return False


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


def primary_mark(state: list_records.ItemState, marks: frozenset[list_records.ItemMark]) -> list_records.ItemMark | None:
    """Find the mark that replaces the saved state in the view."""
    mark = PRIMARY_MARK_BY_STATE.get(state)
    return mark if mark in marks else None


def list_chip(state: list_records.ItemState, *, parked: bool, unread_answer: bool = False, open_ask: bool = False,
              question: bool = False,
              marks: frozenset[list_records.ItemMark] = list_records.NO_ITEM_MARKS) -> ListChip:
    """Find the Show chip for the unread reply, question, or saved state."""
    if unread_answer:
        return ListChip.ANSWERED
    if state is list_records.ItemState.CLOSED:
        return ListChip.CLOSED
    reply = the_list.reply_chip(
        parked=parked, question_state=state if question else list_records.NoQuestionItem.ORDINARY,
        open_ask=open_ask,
    )
    if isinstance(reply, ListChip):
        return reply
    if parked:
        return ListChip.PARKED
    return next((CHIP_BY_MARK[mark] for mark in list_records.ordered_marks(marks) if mark in CHIP_BY_MARK),
                CHIP_BY_STATE[state])


def is_question(item: list_records.ListItem) -> bool:
    """Read a question item: its type is Question, or it is a native question."""
    return (list_records.item_type(item) is list_records.ItemType.QUESTION
            or the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY)


class ListReply(NamedTuple):
    chip: the_list.ReplyChip
    state_pill: ListChip | None


def conversation_membership(item: list_records.ListItem) -> list_exchange.ConversationMembership | None:
    if item.conversation is None:
        return None
    membership = item.conversation.membership()
    if (membership is list_exchange.ConversationMembership.CLOSED
            and item.question_kind is list_records.NoQuestionItem.ORDINARY and item.state is not list_records.ItemState.CLOSED):
        return None
    return membership


def closed_chip(open_question: bool, unread_reply: bool) -> ListChip:
    if unread_reply:
        return ListChip.ANSWERED
    return ListChip.ANSWERING if open_question else ListChip.CLOSED


def item_reply(item: list_records.ListItem, *, parked: bool, unread_reply: bool,
               open_question: bool, open_ask: bool, agent_question: bool,
               open_followup: bool | None = None, answered_to_nate: bool | None = None) -> ListReply:
    """Find the Show chip and the State pill for the row."""
    question_state = item.state if is_question(item) else list_records.NoQuestionItem.ORDINARY
    if not parked and (the_list.answered_question_to_nate(item) if answered_to_nate is None else answered_to_nate):
        question_state = list_records.NoQuestionItem.ORDINARY
    membership = conversation_membership(item)
    if item.state is list_records.ItemState.CLOSED:
        chip = closed_chip(open_question, unread_reply)
        return ListReply(chip, reply_pill(item, chip))
    if item.state is list_records.ItemState.WORKING and membership is list_exchange.ConversationMembership.CLOSED:
        question_state = list_records.NoQuestionItem.ORDINARY
        agent_question = False
    elif membership is list_exchange.ConversationMembership.ANSWERED and not parked and not unread_reply:
        # nate read the answer, so the item shows its own state.
        question_state = list_records.NoQuestionItem.ORDINARY
    elif membership is not None:
        chip = ListChip.PARKED if parked and not unread_reply and membership is not list_exchange.ConversationMembership.CLOSED else ListChip(membership)
        pill = ListChip.NEEDS_ME if open_ask else ListChip(membership)
        return ListReply(chip, reply_pill(item, pill))
    if open_followup is None:
        open_followup = the_list.has_open_followup(item)
    state_reply = the_list.reply_chip(
        # List 680. A saved Tell waits for the producer.
        open_question=open_question or the_list.tell_waits(item),
        open_followup=open_followup, parked=parked, open_ask=open_ask,
        question_to_nate=agent_question, question_state=question_state,
    )
    answered = unread_reply and (parked or not open_followup)
    return ListReply(ListChip.ANSWERED if answered else state_reply, reply_pill(item, state_reply))


def reply_pill(item: list_records.ListItem, chip: the_list.ReplyChip) -> ListChip | None:
    """Use one pill for a question item or an open ask."""
    state_marks = item.marks - {list_records.ItemMark.NEW_ANSWER}
    if isinstance(chip, ListChip) and chip in QUESTION_PILLS and (chip in (ListChip.QUESTION, ListChip.NEEDS_ME)
            or is_question(item) or not state_marks and chip is ListChip.ANSWERING):
        return chip
    return None


def shown_state(item: list_records.ListItem, pill: ListChip | None) -> str:
    mark = primary_mark(item.state, item.marks) or next(
        (mark for mark in STATE_PILL_HIDING_MARKS if mark in item.marks), None)
    if mark is not None:
        return mark.value
    return pill.label if pill is not None else item.state.value


def count_list_row(entry: ListRecord, chip: ListChip, selected: Mapping[str, str],
                   counts: Mapping[str, Counter[str]], *, needs_me: bool, open_ask: bool, agent_question: bool,
                   open_followup: bool, parked: bool, matches_tags: bool, late: bool = False) -> bool:
    question = has_question_to_me(entry, parked=parked, chip=chip, open_ask=open_ask)
    membership = conversation_membership(entry.item)
    chips = (chip,)
    if question and membership is None and agent_question and chip is ListChip.ANSWERED and (open_ask or not parked):
        chips = (ListChip.QUESTION, ListChip.NEEDS_ME) if open_ask else (ListChip.QUESTION,)
    elif question and chip is ListChip.NEEDS_ME and open_ask and agent_question:
        chips += (ListChip.QUESTION,)
    if membership is None and open_followup and not parked and chip is not ListChip.ANSWERING:
        chips += (ListChip.ANSWERING,)
    if question and ListChip.QUESTION not in chips:
        chips += (ListChip.QUESTION,)
    if needs_me and ListChip.NEEDS_ME not in chips:
        chips += (ListChip.NEEDS_ME,)
    elif not needs_me and ListChip.NEEDS_ME in chips:
        chips = tuple(value for value in chips if value is not ListChip.NEEDS_ME) or (ListChip.PARKED,)
    if late:
        chips += (ListChip.LATE,)
    effective = next((choice for choice in chips if choice == selected["show"]), chips[0])
    show_counts = counts["show"]
    before = show_counts["all"]
    item = entry.item
    matches = record_table.count_filter_row(
        FILTER_FACETS, {"itemType": type_value(list_records.item_type(item)), "chip": effective,
                        "owner": item.owner, "producer": item.producer},
        selected, counts, staff_filters=STAFF_FILTERS, count_eligible=matches_tags)
    if show_counts["all"] > before:
        for other in chips:
            if other is not effective:
                show_counts[other] += 1
    return matches


def studio_model(members: staff.StaffSnapshot) -> list_settings.Model:
    keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    return list_settings.read_model(list_records.folder(keeper.id)) if keeper else list_settings.Model.OLD


def new_model(keeper: staff.StaffId) -> bool:
    return list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.NEW


def has_work_question(entry: ListRecord, *, model: list_settings.Model | Literal["read"] = "read") -> bool:
    return bool(list_questions.open_questions(entry.item)) and (
        new_model(entry.keeper) if model == "read" else model is list_settings.Model.NEW)


def has_question_to_me(entry: ListRecord, *, parked: bool, chip: ListChip, open_ask: bool) -> bool:
    """Use the row chip after item_reply accounts for unread replies."""
    if entry.item.state is list_records.ItemState.CLOSED:
        return False
    if chip is ListChip.QUESTION or has_work_question(entry):
        return True
    if conversation_membership(entry.item) is not None or not the_list.question_needs_nate(entry.item):
        return False
    return (chip is ListChip.NEEDS_ME and open_ask) or (chip is ListChip.ANSWERED and (open_ask or not parked))


def chip_word(chip: ListChip, definition: workflow.Definition) -> str:
    if chip.label in list_records.ItemState:
        return definition.word(list_records.ItemState(chip.label))
    if chip.label in list_records.ItemMark:
        return definition.word(list_records.ItemMark(chip.label))
    if chip is ListChip.QUESTION:
        return definition.word(list_records.ItemType.QUESTION)
    return chip.label


class SearchLabels(NamedTuple):
    states: dict[str, str]
    marks: dict[str, str]


def search_labels(definition: workflow.Definition) -> SearchLabels:
    states = {member.value: search_fold.fold(definition.word(member))
              for member in (*list_records.ItemState, *STATE_PILL_HIDING_MARKS)}
    states.update({chip.label: search_fold.fold(chip_word(chip, definition)) for chip in QUESTION_PILLS})
    marks = {mark.value: search_fold.fold(definition.word(mark)) for mark in list_records.ItemMark}
    return SearchLabels(states, marks)


def show_chips(counts: Counter[str], *, item_type: str, show: str, show_closed: bool, questions_to_me: bool,
               definition: workflow.Definition) -> list[record_table.Chip]:
    """Show each chip, with the question chips only where a question item can be (item 1037).

    The selected chip always shows. Closed is left out when the Studio setting hides closed items.
    """
    question_type = item_type == type_value(list_records.ItemType.QUESTION)
    question_chips = (*QUESTION_TYPE_CHIPS, *(chip for chip in (ListChip.NEEDS_ME, ListChip.DELIVERED, ListChip.LATE) if counts[chip]))
    return [record_table.Chip(chip.value,
                              "Questions to me" if questions_to_me and chip is ListChip.QUESTION else html.escape(chip_word(chip, definition)),
                              counts[chip],
                              hidden=chip != show and ((chip not in question_chips) if question_type
                                                       else chip in QUESTION_CHIPS and not counts[chip]))
            for chip in ListChip if show_closed or chip is not ListChip.CLOSED]


class ListRecord(NamedTuple):
    """An item and the fixed producer ID that owns its record."""

    keeper: staff.StaffId
    item: list_records.ListItem

    @property
    def destination(self) -> list_destination.ListDestination:
        return list_destination.ListDestination(self.keeper, self.item.number)

    @property
    def key(self) -> str:
        return f"{self.keeper}/{self.item.id}"

    @property
    def delivery_key(self) -> str:
        entered = self.item.state_entered
        return delivered_key(self.key, self.item.state, entered.isoformat() if isinstance(entered, datetime) else "")


def delivered_key(key: str, state: list_records.ItemState, entered: str) -> str:
    """Identify one delivery by its item and the time it became Delivered."""
    return f"{key}/{entered}" if state is list_records.ItemState.DELIVERED and entered else ""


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
STATE_TONES = {list_records.ItemState.NEW: "state-new", list_records.ItemState.QUEUED: "state-new",
               list_records.ItemState.WORKING: "state-working",
               list_records.ItemState.DELIVERED: "state-delivered",
               list_records.ItemState.CLOSED: "state-closed", list_records.ItemState.ANSWERED: "room",
               list_records.ItemState.SCHEDULED: "scheduled"}
MARK_TONES = {list_records.ItemMark.WAITING_ON_QUESTION: "state-needs-me",
              list_records.ItemMark.NEEDS_ME: "state-needs-me", list_records.ItemMark.BLOCKED: "state-blocked",
              list_records.ItemMark.PAUSED: "state-paused", list_records.ItemMark.NEW_ANSWER: "state-answered"}
TOP_FLAG = ('<svg class="list-top-flag" viewBox="0 0 16 16" aria-hidden="true" focusable="false">'
            '<path d="M3 1v14h1.7V9.6h3.1l.6 1.4H13V3.4H9.2L8.6 2H4.7V1z"/></svg>')
TOP_ITEM_MARK_LABEL = 'role="img" aria-label="Top priority" title="Top priority"'
TOP_ITEM_MARK = f'<span class="list-top-mark" {TOP_ITEM_MARK_LABEL}>' + TOP_FLAG + '</span>'


def top_priority_mark(shown: TopPriority, members: staff.StaffSnapshot, item: list_records.ListItem) -> TopPriorityMark:
    """Read the top item at render time: a closed item, or one of another producer, is not a top item."""
    if shown is TopPriority.HIDDEN:
        return TopPriorityMark.HIDDEN
    producer = members.by_id(item.producer)
    # Only an active producer has a top item, so the item of any other row shows neither the flag nor the button.
    if (item.state == list_records.ItemState.CLOSED or producer is None or producer.kind != "producer"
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


def awaits_check(item: list_records.ListItem) -> bool:
    """A Delivered report waits for Works or Not fixed."""
    return item.state is list_records.ItemState.DELIVERED and isinstance(list_records.ask_report(item), list_records.ListReport)


def _delivered_item_keys(entries: Iterable[ListRecord]) -> frozenset[str]:
    """Identify each current delivery by its item and delivery time."""
    return frozenset(key for entry in entries if (key := entry.delivery_key))


def mark_delivered_seen(root: Path, shown: frozenset[str]) -> None:
    """Save the current deliveries from the displayed Studio snapshot."""
    @record_store.shared_record_folders()
    def update(previous: frozenset[str]) -> frozenset[str]:
        failures = record_store.RecordReadFailures()
        read_errors: dict[Path, Exception] = {}
        scanned = the_list.display_list_records(include_closed=False, sources=failures,
                                                 on_read_error=read_errors.__setitem__)
        current = _delivered_item_keys(ListRecord(row.keeper, row.item) for row in scanned)
        if failures.unavailable or read_errors:
            if shown - current:
                raise OSError("Some displayed deliveries could not be read.") from next(iter(read_errors.values()), None)
            return previous | shown
        return (previous | shown) & current

    console.update_seen_items(root, DELIVERED_NEWS_SCOPE, update, recover_invalid=True)


def delivered_seen(root: Path) -> frozenset[str]:
    """Save the first delivery baseline after a complete List scan."""
    def current() -> frozenset[str]:
        failures = record_store.RecordReadFailures()
        errors: dict[Path, Exception] = {}
        keys = the_list.display_projected_list_records(
            lambda row: delivered_key(row.summary.key, row.summary.state, row.studio.facts["state_entered"]),
            lambda keeper, item, _: ListRecord(keeper, item).delivery_key,
            sources=failures, on_read_error=errors.__setitem__)
        if errors:
            path, error = next(iter(errors.items()))
            raise list_records.IncompleteListScan(f"{path}: {error}") from error
        if failures.unavailable:
            raise list_records.IncompleteListScan("The List folder is unavailable.")
        return frozenset(filter(None, keys))

    return console.seen_items(root, DELIVERED_NEWS_SCOPE, current, recover_invalid=True)


def _delivered_news_markup() -> str:
    return ('<template data-studio-delivery-news><span class="new-mark" role="img" aria-label="New">'
            + page_frame.icon_svg("sparkle") + '</span></template>')


@change_store.session
def waiting_updates(request: console.NewsRequest) -> frozenset[str]:
    """Identify each unread update by its record and time."""
    scan = the_list.list_projections()
    if scan.unindexed:
        raise list_records.IncompleteListScan("The List index is still refreshing.")
    rows = tuple(row.summary for row in scan.rows)
    keys = {key for row in rows if row.state is not list_records.ItemState.CLOSED
            for key in row.reviews if change_review.split_row_key(key) is not None
            or change_store.native(key) or re.fullmatch(r"hana/[AD]\d+", key)}
    changes: ReviewRecords = (review_page.read_linked_changes(request.root, keys, staff.snapshot(), zone=user_zone())
                              if keys else {})
    updates: set[str] = set()
    for row in rows:
        if isinstance(row.news_time, datetime):
            updates.add(f"{row.key}/{row.news_time.isoformat()}")
        if changes and row.state is not list_records.ItemState.CLOSED:
            for change, _ in _linked_changes(row.keeper, row, changes).linked:
                for answer in review_page.unread_linked_change_answers(change):
                    updates.add(f"{row.key}/{change.key}/{answer.time.isoformat()}")
    return frozenset(updates)


def owner_name(members: staff.StaffSnapshot, owner: list_records.ItemOwner) -> str:
    if isinstance(owner, list_records.UnassignedOwner):
        return str(owner)
    row = page_frame.owner_row(members, owner)
    return row.name if row is not None else members.page_name(owner)


def eta_text(eta: list_records.Eta | list_records.LegacyEtaWord, today: datetime) -> str:
    if isinstance(eta, datetime):
        return list_time(eta, today)
    if isinstance(eta, list_records.EtaRange):
        return list_time(eta.earliest, today) + " – " + list_time(eta.latest, today)
    return list_records.eta_text(eta)


def item_created_text(opened: list_records.Timestamp, zone: tzinfo | None) -> str:
    if not isinstance(opened, datetime):
        return ""
    local = opened.astimezone(zone)
    return f"Created {local:%b} {local.day}, {local:%H:%M %Z}"


@dataclass(frozen=True)
class UpcomingSeriesRun:
    selected: list_records.SeriesRun
    series: list_records.ScheduledSeries


@dataclass(frozen=True)
class ExhaustedSeries:
    series: list_records.ScheduledSeries


type DisplayedSchedule = list_records.NoSchedule | list_records.ScheduledRun | UpcomingSeriesRun | ExhaustedSeries


def schedule_display(item: list_records.ListItem) -> DisplayedSchedule:
    schedule = item.schedule
    if item.state is list_records.ItemState.SCHEDULED:
        if isinstance(schedule, list_records.ScheduledRun):
            return schedule
        if isinstance(schedule, list_records.ScheduledSeries):
            run = schedule.next_run()
            if isinstance(run, list_records.SeriesRun):
                return UpcomingSeriesRun(run, schedule)
            return ExhaustedSeries(schedule)
    return list_records.NoSchedule.UNSET


def schedule_label(schedule: DisplayedSchedule, today: datetime) -> str:
    if isinstance(schedule, list_records.ScheduledRun):
        return "Starts " + short_list_time(schedule.start, today.tzinfo)
    if isinstance(schedule, (UpcomingSeriesRun, ExhaustedSeries)):
        series = schedule.series
        words = series.describe()
        if isinstance(schedule, UpcomingSeriesRun):
            return words + " · next " + short_list_time(schedule.selected.run.start, today.tzinfo)
        return words + " · No next run"
    return ""


def displayed_work(item: list_records.ListItem, schedule: DisplayedSchedule) -> tuple[list_records.Eta, str]:
    if isinstance(schedule, list_records.ScheduledRun):
        return schedule.start, schedule.words
    if isinstance(schedule, UpcomingSeriesRun):
        return schedule.selected.run.start, schedule.selected.run.words
    if isinstance(schedule, ExhaustedSeries):
        return list_records.EtaStatus.NO_ETA_YET, schedule.series.first.words
    eta = the_list.working_eta(item.eta) if item.state is list_records.ItemState.WORKING else item.eta
    return eta, item.next_step


def check_row_html(item: list_records.ListItem | list_records.ListSummary, today: datetime, *, parked: bool) -> str:
    # A closed item has no next check to show.
    if parked or item.state == list_records.ItemState.CLOSED:
        return ""
    check = item.next_check
    if isinstance(check, datetime):
        value = html.escape(short_list_time(check, today.tzinfo))
        if check < today:
            return f'<small data-list-check><span class="warning">Check overdue {value}</span></small>'
        return f'<small data-list-check>Check {value}</small>'
    if isinstance(check, list_records.CheckCondition):
        return f'<small data-list-check>Check: {html.escape(check.text)}</small>'
    return ""


ETA_LINES = re.compile(r"([A-Z][a-z]{2} \d{1,2}) (\d{2}:\d{2} \S+)")


def eta_lines_html(text: str) -> str:
    """List 1088: a dated ETA shows the date on one line and the time under it."""
    if match := ETA_LINES.fullmatch(text):
        return f'<b>{html.escape(match[1])}</b> <small>{html.escape(match[2])}</small>'
    return html.escape(text)


def eta_cell_text(eta: list_records.Eta, today: datetime) -> str:
    if isinstance(eta, datetime):
        return short_list_time(eta, today.tzinfo)
    if isinstance(eta, date):
        return f"{eta:%b} {eta.day}"
    if isinstance(eta, list_records.EtaRange):
        return eta_cell_text(eta.earliest, today) + " – " + eta_cell_text(eta.latest, today)
    return list_records.eta_text(eta)


def parked_label(moment: datetime | list_records.ParkUntilDelivered, zone: tzinfo) -> str:
    # Keep the delivery value in the save response for existing List tabs.
    return short_list_time(moment, zone) if isinstance(moment, datetime) else question_path.write_later(moment)


def parking_notice_label(moment: datetime | list_records.ParkUntilDelivered, zone: tzinfo) -> str:
    def time_label(time: datetime) -> str:
        local = time.astimezone(zone)
        if local.hour or local.minute:
            return local.strftime("%Y-%m-%d %H:%M %Z")
        return local.date().isoformat()

    label = question_path.later_label(moment, time_label)
    return f"until {label}" if isinstance(moment, datetime) else label.lower()


def shown_list_text(value: str | list_records.PageFeedback) -> str:
    """Omit local IDs from generated sources, status lines and notices. Keep the saved words for delivery."""
    if isinstance(value, str):
        if re.fullmatch(r"Marked read: Q[1-9][0-9]*", value):
            return "Marked read"
        return re.sub(r"^(Found work on L[1-9]\d*) W[1-9]\d*(\.?)\Z", r"\1\2", value)
    if value.action == "go-no":
        return re.sub(r"^(nate pressed No on the Go request) A[1-9]\d*(?= of L[1-9]\d* \()", r"\1", value.words)
    if value.action == "action-words":
        if picture := the_list.question_picture(value):
            return value.words.partition("/")[0] + "\n" + picture[2]
        return re.sub(r"^(L[1-9]\d*) W[1-9]\d*: ", r"\1: ", value.words)
    return value.words


def field_html(field: str, value: object, today: datetime, names: staff_names.StaffNames,
               *, definition: workflow.Definition) -> str:
    if field == "marks":
        marks = list_records.ordered_marks(cast(frozenset[list_records.ItemMark], value))
        return ", ".join(html.escape(definition.word(mark)) for mark in marks) or "None"
    if isinstance(value, (list_records.ItemState, list_records.ItemType)):
        return html.escape(definition.word(value))
    if field in ("owner", "producer"):
        owner = cast(list_records.ItemOwner, value)
        return names.html(owner, owner_name(names.members, owner))
    if field == "eta":
        eta = cast(list_records.Eta | list_records.LegacyEtaWord, value)
        return item_text_html(eta.text) if isinstance(eta, list_records.EtaDescription) else html.escape(eta_text(eta, today))
    if field == "parked_until":
        if not isinstance(value, (datetime, list_records.ParkUntilDelivered)):
            return "Not parked"
        zone = today.tzinfo
        assert zone is not None
        return parked_label(value, zone)
    if isinstance(value, datetime):
        if field == "next_check":
            return html.escape(short_list_time(value, today.tzinfo))
        return html.escape(list_time(value, today))
    if isinstance(value, list_records.CheckCondition):
        return item_text_html(value.text)
    if field in ("next_step", "latest_status", "done_when", "closing_words", "description"):
        if field == "latest_status":
            value = shown_list_text(cast(str, value))
        # The latest status can have the words of nate after a label.
        return pasted_image.render_joined_words(cast(str, value) or "Not recorded", lambda words: item_text_html(words, paragraphs=True))
    if field == "unit":
        reference = cast(str, value)
        member = names.members.by_id(staff.StaffId(reference))
        return names.html(reference, member.name if member is not None else "") or "Not recorded"
    if field == "blocked_by":
        dependencies = cast(tuple[list_records.ItemDependency, ...], value)
        return item_text_html(", ".join(f"L{entry.number} ({entry.condition})" for entry in dependencies)) or "None"
    if field == "related_to":
        return ", ".join(f"#{number}" for number in cast(tuple[int, ...], value)) or "None"
    if field == "requested_by":
        requester = cast(list_records.ListRequester, value)
        if isinstance(requester, list_records.RequestedBy) or requester.endswith(new_item_dialog.NO_STAFF_ROW):
            return html.escape(requester)
        return html.escape(owner_name(names.members, staff.StaffId(requester)))
    if field == "state":
        return html.escape(cast(str, value)) or "Not recorded"
    if field == "start_delay_hours":
        return html.escape(start_delay_choice(cast(int, value)))
    return item_text_html(cast(str, value)) or "Not recorded"


def source_label_html(source: str, names: staff_names.StaffNames) -> str:
    if re.fullmatch(r"plan conversion [0-9]+, request owner-move-plan-\S+", source):
        return html.escape(list_records.OWNER_MOVE_SOURCE)
    filing = new_item_dialog.command_filing_source(source)
    if isinstance(filing, new_item_dialog.CommandFiling):
        return change_page.command_filing_source_html(filing, names)
    return names.html(source, owner_name(names.members, staff.StaffId(source)))


def log_source_html(source: str, names: staff_names.StaffNames) -> str:
    return " <small>— " + source_label_html(source, names) + "</small>"


def time_html(moment: datetime, today: datetime) -> str:
    return f'<time datetime="{moment.isoformat()}">{html.escape(short_list_time(moment, today.tzinfo))}</time>'


def log_row(index: str, moment: datetime, body: str, today: datetime, *,
            question: Literal["Question", "Answer"] | None = None, answerer: str = "", unread: bool = False) -> str:
    """List 2495: an answer row names who answered: "Answer from <name>".

    List 2346: an ask or park that Mark read kept unread shows an Unread tag.
    """
    color_class = ''
    if question is not None:
        color_class = ' class="question"'
        label = f"Answer from {answerer}" if question == "Answer" and answerer else question
        body = f'<strong>{label}</strong>' + body
    elif unread:
        color_class = ' class="log-unread"'
    tag = '<span class="list-state state-needs-me log-unread-tag">Unread</span>' if unread else ''
    return (f'<li{color_class} data-log-index="{index}">' + time_html(moment, today) + '<div>' + body + '</div>'
            + tag + '</li>')


def closed_with_investigation(item: list_records.ListItem) -> bool:
    return item.state is list_records.ItemState.CLOSED and any(key.startswith("investigation/") for key in item.reviews)


def log_field_html(field: str, value: object, today: datetime, names: staff_names.StaffNames, evidence_id: str,
                   record: ListRecord, *, definition: workflow.Definition) -> str:
    keeper = record.keeper
    if field == "related_to":
        return ", ".join(f'<a data-list-linked-card aria-haspopup="dialog" href="{html.escape(item_link(keeper, number))}">'
                         + f'#{number}</a>' for number in cast(tuple[int, ...], value)) or "None"
    if field == "evidence":
        text = item_text_html(cast(str, value), review_labels=closed_with_investigation(record.item)) or "Not recorded"
        return f'<details class="log-evidence"><summary id="{evidence_id}">Details</summary><div>{text}</div></details>'
    return field_html(field, value, today, names, definition=definition)


def repeats_question(value: object, asked: frozenset[str]) -> bool:
    """Item 1029: a text that is the question, or its start, repeats the question."""
    text = value.strip().removesuffix("…").strip() if isinstance(value, str) else ""
    return bool(text) and any(words.startswith(text) for words in asked)


# List 1678: words that only say that an answer came; they add no fact to a status.
ANSWER_REPORT_WORDS = frozenset({"a", "an", "the", "and", "is", "was", "it", "this", "that", "to", "of", "for",
                                 "answer", "answers", "answered", "question", "says", "said", "specifies",
                                 "specified", "chose", "chosen", "by", "with", "from"})
# A sentence start that only says who answered and when. It matches the form, so each answerer fits.
ANSWER_REPORT = re.compile(r"""
    (?:^|(?<=[.!?]\s))
    (?: (?!(?:[Tt]he\ [\w/-]+\ )?(?:not|never|nobody)\b)              # a negation is a fact, not a person
        (?:[Tt]he\ (?:[a-z][\w/-]*\ ){1,2}|(?:You|[a-z][\w/-]*)\ )(?:has\ )?  # the person, then what the person did
        (?: (?:answered|replied)(?:\ (?:the|your)\ question)?
          | said|says|chose|specified|specifies
          | (?:gave|put|wrote|sent)\ (?:the|an)\ (?:answer|reply)(?:\ on\ the\ item)? )
      | (?:[Aa]nswered\ by|[Tt]he\ (?:answer|reply)\ (?:from|of|by))\ (?:the\ )?[a-z][\w/-]* )\b
    (?: ,?(?:\ (?:on|at|about))*                                       # the date and the clock time
        \ (?: [A-Z][a-z]{2}\ \d{1,2}(?:,\ \d{4})? | \d{1,2}:\d{2}(?:\ (?:[A-Z]{3,4}|\+\d{2}))? )\b )*
    """, re.VERBOSE)


def status_words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", text.lower()))


def repeats_answer(value: str, answers: tuple[str, ...]) -> bool:
    """List 1678: a status repeats an answer when it adds only who answered, when, or words of the question or answer."""
    added = status_words(ANSWER_REPORT.sub(" ", value)) - ANSWER_REPORT_WORDS
    return bool(answers) and bool(value.strip()) and added <= status_words(" ".join(answers))


def asked_words(item: list_records.ListItem) -> frozenset[str]:
    """Item 1029: the words of a question item's question, which its body and log show one time."""
    if the_list.question_item(item) is list_records.NoQuestionItem.ORDINARY:
        return frozenset()
    texts = (the_list.item_description(item), *(exchange.question for exchange in item.filed_exchanges))
    return frozenset(text.strip() for text in texts if text.strip())


class VisibleLogField(NamedTuple):
    label: str
    formatter: str
    value: object


def log_entry_html(change: list_records.ItemChange, index: int, today: datetime, names: staff_names.StaffNames,
                   fields: Mapping[str, object], evidence_id: str, record: ListRecord,
                   visible_fields: Sequence[VisibleLogField], *, unread: bool = False,
                   definition: workflow.Definition, model: list_settings.Model | Literal["both"],
                   link: Callable[[str], str], labels: history_links.LinkLabels) -> str:
    keeper = record.keeper
    content = change.what
    by = log_source_html(shown_list_text(the_list.source_without_clock(change.source)), names)
    question: Literal["Question", "Answer"] | None = None
    answerer = ""
    if isinstance(content, list_records.FieldChange):
        heading = content.action + by
        body = f'<strong>{heading}</strong>'
        if isinstance(schedule := fields.get("schedule"), (list_records.ScheduledRun, list_records.ScheduledSeries)):
            run = schedule.first if isinstance(schedule, list_records.ScheduledSeries) else schedule
            body += f'<p>Starts {html.escape(short_list_time(run.start, today.tzinfo))}</p>'
            if isinstance(schedule, list_records.ScheduledSeries):
                body += '<p>' + html.escape(schedule.rule.describe(run.start)) + '</p>'
            body += link(item_text_html(run.words, paragraphs=True))
            if isinstance(schedule, list_records.ScheduledSeries):
                for exception in schedule.exceptions:
                    if isinstance(exception.run, list_records.ScheduledRun):
                        body += f'<p>Run {exception.number} · {html.escape(short_list_time(exception.run.start, today.tzinfo))}</p>'
                        body += link(item_text_html(exception.run.words, paragraphs=True))
        if visible_fields:
            body += '<dl>'
            for label_field, field, value in visible_fields:
                heading_word = (definition.word(list_records.ItemMark.NEEDS_ME)
                                if field == "needs_me_sentence" else FIELD_LABELS[label_field])
                label = names.role_label(label_field, heading_word)
                text = log_field_html(field, value, today, names, evidence_id, record, definition=definition)
                if (field == "blocked_by" and model is not list_settings.Model.OLD
                        and list_records.item_type(record.item) is list_records.ItemType.TASK):
                    dependencies = cast(tuple[list_records.ItemDependency, ...], value)
                    if dependencies and all(link.condition == the_list.AFTER_CONDITION for link in dependencies):
                        if model == "both":
                            _ = link(text)
                        label = "After"
                        text = item_names(tuple(link.number for link in dependencies))
                    else:
                        label = "Dependencies"
                body += f'<dt>{label}</dt><dd>{link(text)}</dd>'
            body += '</dl>'
        return log_row(str(index), change.time, body, today, unread=unread)
    elif isinstance(content, list_records.PageFeedback):
        if (content.assignment_notice or not content.can_deliver()
                or (content.state == "sent" and (content.action == "follower-start" or the_list.question_picture(content)))):
            return ""
        label = ("Words for" if content.studio_save_notice else
                 ("Start message" if content.start_message else
                  "Message" if content.origin is list_records.PageNoticeOrigin.OWNER_MOVE else "Feedback")
                 + {"pending": " for", "sent": " sent to", "alerted": " could not reach"}[content.state])
        if content.action_words_unconfirmed:
            label = "Feedback delivery unconfirmed to"
        recipients = " and ".join(names.html(identity, owner_name(names.members, identity))
                                  for identity in (content.failed_recipients or content.recipient_ids(keeper)))
        body = label + " " + recipients + ("" if content.start_message else by)
        body += item_text_html(shown_list_text(content), paragraphs=True)
    elif isinstance(content, list_records.QuestionAnswered):
        question = "Answer"
        answerer = source_label_html(the_list.source_without_clock(change.source), names)
        body = ""
    elif isinstance(content, list_records.ReturnedAnswer):
        question = "Answer"
        answerer = source_label_html(the_list.source_without_clock(change.source), names)
        body = item_text_html(content.words, paragraphs=True)
    elif isinstance(content, list_records.QuestionClosed):
        question = "Question"
        closed, = the_list.shown_questions(record.item, (content.question,))
        following = next((entry for entry in record.item.log[index + 1:]
                          if not isinstance(entry.what, list_records.QuestionClosed)), None)
        ended = following and following.time == change.time and isinstance(following.what, list_records.QuestionRequestReceipt)
        body = (" ended" if ended else " closed with the item") + by + item_text_html(closed.words, paragraphs=True)
    elif isinstance(content, list_records.MarkedRead):
        body = "Marked read" + by
    elif isinstance(content, list_records.Reopened):
        body = "Reopened" + by
    elif isinstance(content, list_records.UnparkedForDelivery):
        reason = content.reason
        body = ("Unparked because a linked change is ready."
                if isinstance(reason, list_records.LinkedChangeDelivered)
                else "Unparked because the item was delivered.")
        body += by
    elif isinstance(content, list_records.Unparked):
        body = "Unparked" + by
    elif isinstance(content, list_records.ReviewLinksChanged):
        body = html.escape(labels.words(content))
    elif isinstance(content, list_records.EvidenceCopyRemoved):
        body = f"Removed the migration copy of {content.copy} from {FIELD_LABELS['evidence']}" + by
    elif isinstance(content, list_records.AgentQuestionAsked):
        asked_by = content.question.asker
        body = (names.html(asked_by, owner_name(names.members, asked_by))
                + " asked · " + html.escape(content.question.words))
    elif isinstance(content, list_records.AgentQuestionAnswered):
        response = content.question.status
        assert isinstance(response, list_records.AgentQuestionAnswer)
        parts = ["You answered"]
        if isinstance(response.answer, list_records.FoundWorkAnswer):
            parts.append(response.answer.label)
        if isinstance(response.number, int):
            parts.append(link(f"Item {response.number}"))
        if response.words:
            parts.append(link(item_text_html(response.words)))
        return log_row(str(index), change.time, " · ".join(parts), today, unread=unread)
    elif isinstance(content, list_records.AgentQuestionWithdrawn):
        withdrawal = content.question.status
        assert isinstance(withdrawal, list_records.AgentQuestionWithdrawal)
        body = "Question withdrawn · " + html.escape(withdrawal.reason)
    elif isinstance(content, list_records.AskWithdrawn):
        body = "Ask withdrawn" + by + " " + html.escape(content.reason)
    elif isinstance(content, (list_records.AskOpened, list_records.GoGiven)):
        ask = content.ask
        target = names.html(ask.target, owner_name(names.members, ask.target))
        if isinstance(ask.status, list_records.ChoiceAnswered):
            body = "Answered " + link(html.escape(ask.status.answer)) + by + ": "
        elif isinstance(ask.details, list_records.ChoiceDetails):
            body = "Asked nate to choose " + " / ".join(link(html.escape(answer)) for answer in ask.details.answers) + by + ": "
        elif isinstance(content, list_records.AskOpened):
            body = "Asked nate for " + ("a go" if ask.kind is list_records.AskKind.GO else "approval") + by + ": "
        else:
            body = f"<strong>{ASK_BUTTONS[ask.kind]}</strong>" + by + ": "
        body += link(item_text_html(ask.what)) + " → " + target
        return log_row(str(index), change.time, body, today, unread=unread)
    elif isinstance(content, list_records.GoNotDelivered):
        recipient = names.html(content.recipient, owner_name(names.members, content.recipient))
        label = "Answer" if content.ask.kind is list_records.AskKind.CHOICE else "Go"
        body = label + " not delivered to " + recipient + by + ": " + item_text_html(content.ask.what)
    elif isinstance(content, (list_records.GoStateChanged, list_records.GoReturned)):
        ask = content.ask
        body = f"Go request is {html.escape(ask.state.replace('_', ' '))}" + by
        if isinstance(content, list_records.GoReturned):
            body += ": " + item_text_html(content.reason)
        elif isinstance(ask.status, list_records.GoResult):
            body += ": " + item_text_html(ask.status.result)
    elif isinstance(content, str):
        body = item_text_html(shown_list_text(content)) + by
    else:
        return ""
    return log_row(str(index), change.time, link(body), today, question=question, answerer=answerer, unread=unread)


class ItemLog(NamedTuple):
    rows: tuple[str, ...]
    url_candidates: list[list_records.ItemChange]
    unit_label: str

    @property
    def markup(self) -> str:
        return "".join(self.rows)


def item_log(record: ListRecord, today: datetime, names: staff_names.StaffNames,
             unread_answers: frozenset[list_records.UnreadAnswerId], *,
             holders: Mapping[str, the_list.ReviewHolder] = history_links.NO_HOLDERS,
             extra_rows: Sequence[tuple[datetime, str]] = (), link: Callable[[str], str] = str,
             shown_filed_answers: Collection[list_records.ReturnedAnswerId] = (),
             show_list_questions: bool = False, model: list_settings.Model | Literal["read", "both"] = "read",
             definition: workflow.Definition = workflow.FIXED) -> ItemLog:
    item = record.item
    labels = history_links.LinkLabels(item, holders)
    row_id = html.escape(record.key.replace("/", "-"), quote=True)
    answers = {question.question_id for question in item.questions if question.answer is not None}
    answer_entries: dict[str, list_records.ItemChange] = {}
    rows: list[tuple[datetime, str]] = []
    url_candidates: list[list_records.ItemChange] = []
    if model == "read":
        model = list_settings.read_model(list_records.folder(record.keeper))
    use_new_model = model is list_settings.Model.NEW
    asked = asked_words(item)
    kept_unread = ({id(change) for change in list_records.unread_changes(item)}
                   if the_list.question_read_kept_updates(item) else set[int]())
    for index, (change, fields) in enumerate(zip(item.log, the_list.log_field_changes(item), strict=True)):
        content = history_links.event(change.what)
        # The page has no word for these fields, so the line would be empty.
        if (isinstance(content, list_records.FieldChange) and content.action == "Updated"
                and list_records.DISPLAY_LOG_FIELDS.isdisjoint(content.fields)):
            continue
        if isinstance(content, list_records.ReturnedAnswer) and content.identity in shown_filed_answers:
            if has_item_link_text(content.words):
                url_candidates.append(change)
        elif isinstance(content, list_records.QuestionAnswered) and content.question_id in answers:
            answer_entries[content.question_id] = change
        elif isinstance(content, list_records.ReviewLinksChanged) and item.question_kind is not list_records.NoQuestionItem.ORDINARY:
            continue
        elif not list_records.is_page_request_receipt(change):
            if index == 0 and the_list.closed_import(item) and owner_name(names.members, item.owner) == staff.NAME_UNAVAILABLE:
                for field in ("owner", "requested_by"):
                    if fields.get(field) == item.owner:
                        fields[field] = imported_owner_name(names.members, item.reviews)
            visible: list[VisibleLogField] = []
            for key, value in fields.items():
                if use_new_model and key == "unit":
                    unit = cast(str, value)
                    member = names.rows.get(unit)
                    # An old log entry can hold the name of the owner in place of the staff ID.
                    owner = fields.get("owner")
                    owner_member = names.rows.get(owner) if isinstance(owner, str) else None
                    if not unit or unit == owner or (member is not None and member == owner_member):
                        continue
                    # The Unit formatter keeps the saved text for an unknown staff ID.
                    visible.append(VisibleLogField("owner", "owner", member.id) if member is not None
                                   else VisibleLogField("owner", "unit", unit))
                elif key not in ("schedule", "closer_name") and not repeats_question(value, asked):
                    visible.append(VisibleLogField(key, key, value))
            if (use_new_model and fields.get("unit") == "" and not visible
                    and isinstance(content, list_records.FieldChange) and content.action == "Updated"
                    and not isinstance(fields.get("schedule"), (list_records.ScheduledRun, list_records.ScheduledSeries))):
                continue
            entry = change if content is change.what else replace(change, what=content)
            markup = log_entry_html(entry, index, today, names, fields, f"list-evidence-{row_id}-{index}", record, visible,
                                    unread=id(change) in kept_unread, definition=definition, model=model, link=link,
                                    labels=labels)
            rows.append((change.time, markup))
            if (has_item_link_text(markup) or isinstance(content, list_records.FieldChange) and "evidence" in content.fields
                    or isinstance(content, (list_records.AskOpened, list_records.GoGiven, list_records.GoNotDelivered))
                    and has_item_link_text(content.ask.why)):
                url_candidates.append(change)
    for question in the_list.shown_questions(item, item.questions):
        if show_list_questions:
            continue
        answer = question.answer
        identity = question.question_id
        if item.question_kind is list_records.NoQuestionItem.ORDINARY and (answer is None or identity in unread_answers):
            continue
        asked = datetime.fromisoformat(question.asked_at).astimezone(UTC)
        question_body = log_source_html("nate", names)
        rows.append((asked, log_row(f"{identity}-asked", asked,
                                   question_body + link(item_text_html(question.words, paragraphs=True)), today,
                                   question="Question")))
        if answer is not None:
            answer_entry = answer_entries.get(identity)
            answered = (answer_entry.time if answer_entry is not None
                        else datetime.fromisoformat(answer.answered_at).astimezone(UTC))
            source = question_answerer(record, question)
            rows.append((answered, log_row(f"{identity}-answered", answered,
                                           link(item_text_html(answer.text, paragraphs=True)), today,
                                           question="Answer", answerer=source_label_html(source, names))))
    rows.reverse()
    rows.extend(extra_rows)
    if (extra_rows or answers.difference(unread_answers) or any(map(list_records.is_change_history, item.log))
            or (item.questions and item.question_kind is not list_records.NoQuestionItem.ORDINARY)):
        rows.sort(key=lambda row: row[0], reverse=True)
    return ItemLog(tuple(markup for _, markup in rows), url_candidates, FIELD_LABELS["owner" if use_new_model else "unit"])


def item_link(keeper: staff.StaffId, number: int, *, only_item: bool = False) -> str:
    return page_frame.list_item_fragment(keeper, number, only_item=only_item)


class NoSignedPriority(Enum):
    ABSENT = "the form has no observed top priority"


type SignedPriority = staff.PriorityRevision | staff.LegacyTopPriority | NoSignedPriority


NO_TYPE = "no-type"


def type_artwork(kind: list_records.ItemType, draw_icon: Callable[[str], str]) -> tuple[str, str]:
    if kind is list_records.ItemType.SCHEDULED:
        return CLOCK_ICON, "light-dark(#12666d,#62d7dd)"
    icon, color = page_frame.ITEM_TYPE_STYLES[kind.value.lower()]
    return draw_icon(icon), color


def type_icon(kind: list_records.ItemType | list_records.NoItemType, *, linked_icon_id: str = "",
              draw_icon: Callable[[str], str] = page_frame.item_type_icon, model: list_settings.Model = list_settings.Model.OLD,
              definition: workflow.Definition) -> str:
    """Draw the icon before the title if the item has a type."""
    if isinstance(kind, list_records.NoItemType):
        return ""
    label = html.escape(definition.word(kind))
    if linked_icon_id and kind is list_records.ItemType.PLAN:
        artwork, color = draw_icon("clapperboard"), "var(--ink)"
    elif linked_icon_id or kind in list_workflows.offered_types(model):
        artwork, color = type_artwork(kind, draw_icon)
    else:
        return f'<span data-item-type="{kind.value.lower()}">{label}</span> '
    tooltip = (f'id="{html.escape(linked_icon_id, quote=True)}" aria-description="{label}" tabindex="0"'
               if linked_icon_id else f'title="{label}"')
    return (f'<span class="list-type" role="img" aria-label="{label}" {tooltip} '
            + f'data-item-type="{kind.value.lower()}" style="color:{color}">' + artwork + '</span>')


def type_value(kind: list_records.ItemType | list_records.NoItemType) -> str:
    """Name a type in the row data and the type query."""
    return NO_TYPE if isinstance(kind, list_records.NoItemType) else kind.value.lower()


def type_chips(counts: Counter[str], *, untyped: bool, model: list_settings.Model = list_settings.Model.OLD,
               definition: workflow.Definition) -> list[record_table.Chip]:
    """Show All, then each type with its icon and count, then No type while an item has no type (item 753)."""
    chips = [record_table.Chip("all", "All", counts["all"])]
    for kind in list_workflows.offered_types(model):
        value = type_value(kind)
        artwork, color = type_artwork(kind, page_frame.item_type_icon)
        label = f'<span class="list-type-chip" style="color:{color}">' + artwork + '</span>' + html.escape(definition.word(kind))
        chips.append(record_table.Chip(value, label, counts[value]))
    if untyped:
        chips.append(record_table.Chip(NO_TYPE, "No type", counts[NO_TYPE]))
    return chips


def state_badge(state: list_records.ItemState, *, definition: workflow.Definition) -> str:
    return f'<span class="list-state {STATE_TONES.get(state, "muted")}">{html.escape(definition.word(state))}</span>'


def state_pill_hidden(item: list_records.ListItem | list_records.ListSummary) -> bool:
    return not item.marks.isdisjoint(STATE_PILL_HIDING_MARKS)


def row_marks(item: list_records.ListItem | list_records.ListSummary, pill: ListChip | None, *,
              new_answer: bool) -> tuple[list_records.ItemMark, ...]:
    """Give the marks that a row shows. A reply pill replaces each mark except New answer."""
    marks = item.marks if pill is None or state_pill_hidden(item) else list_records.NO_ITEM_MARKS
    marks -= {list_records.ItemMark.NEW_ANSWER}
    return tuple(list_records.ordered_marks(marks | {list_records.ItemMark.NEW_ANSWER} if new_answer else marks))


class ItemBadgeLocation(Enum):
    SUMMARY = "summary"
    SEQUENCE = "Sequence"


def step_word(step: list_records.WorkStep | list_records.NoStep, definition: workflow.Definition) -> str:
    if isinstance(step, list_records.NoStep):
        return ""
    word = definition.word(step)
    return "" if word == definition.word(list_records.ItemState.WORKING) else word


def item_state_badges(item: list_records.ListItem | list_records.ListSummary, pill: ListChip | None = None, *, show_saved_answer: bool = True,
                      location: ItemBadgeLocation = ItemBadgeLocation.SUMMARY, question_late: bool = False,
                      step: str = "",
                      definition: workflow.Definition) -> str:
    """Show the marks and omit the state pill for a Blocked or Paused item."""
    hides_state = state_pill_hidden(item)
    # List 2495: nate approved the Late mark (image 53eec4561609).
    late = ('<span class="list-state state-blocked" data-question-late>Late</span>'
            if location is ItemBadgeLocation.SUMMARY and question_late else '')
    if pill is not None and not hides_state:
        return f'<span class="list-state {QUESTION_PILLS[pill]}">{html.escape(chip_word(pill, definition))}</span>' + late
    primary = primary_mark(item.state, item.marks)
    pills: list[str] = []
    if primary is not None:
        pills.append(f'<span class="list-state {MARK_TONES[primary]}">{html.escape(definition.word(primary))}</span>')
    elif not hides_state:
        pills.append(state_badge(item.state, definition=definition))
        if item.state is list_records.ItemState.WORKING and step:
            pills.append(f'<span class="list-step" data-item-step>{html.escape(step)}</span>')
    for mark in row_marks(item, pill, new_answer=show_saved_answer and list_records.ItemMark.NEW_ANSWER in item.marks):
        if mark is primary:
            continue
        answer = ' data-new-answer' if location is ItemBadgeLocation.SUMMARY and mark is list_records.ItemMark.NEW_ANSWER else ''
        pills.append(f'<span class="list-state {MARK_TONES[mark]}" data-item-mark{answer}>{html.escape(definition.word(mark))}</span>')
    return "".join(pills) + late


def new_answer_html(definition: workflow.Definition) -> str:
    label = html.escape(definition.word(list_records.ItemMark.NEW_ANSWER))
    return question_path.NEW_ANSWER_HTML.replace(question_path.NEW_ANSWER, label)


def shows_new_answer(item: list_records.ListItem, reply: ListReply, replies: UnreadItemReplies) -> bool:
    """Tell if the row shows New answer. The search uses the same answer."""
    return reply.chip is ListChip.ANSWERED or (item.conversation is not None and bool(replies.list_ids))


def state_note_html(item: list_records.ListItem) -> str:
    """Say under the state pill what nate does for a Needs me item, or the other items a Blocked item waits for.

    An After link names its wait in the waits line, so this note names only the other dependencies.
    """
    others = [str(dependency.number) for dependency in item.blocked_by
              if dependency.condition != the_list.AFTER_CONDITION]
    if list_records.ItemMark.NEEDS_ME in item.marks and item.needs_me_sentence:
        mark = list_records.ItemMark.NEEDS_ME
        words = "You: " + html.escape(item.needs_me_sentence)
    elif list_records.ItemMark.BLOCKED in item.marks and others:
        mark = list_records.ItemMark.BLOCKED
        words = "Waits for " + ("item " + others[0] if len(others) == 1
                                else "items " + ", ".join(others[:-1]) + " and " + others[-1])
    else:
        return ""
    return (f'<small class="list-state-note {MARK_TONES[mark]}" data-state-note="{mark.value}">'
            f'{words}</small>')


def needs_me_html(item: list_records.ListItem) -> str:
    """Show first in an open Needs me item the same sentence as the row note."""
    item = the_list.settled_item(item)
    if list_records.ItemMark.NEEDS_ME not in item.marks or not item.needs_me_sentence:
        return ""
    return ('<section class="list-needs-me" data-needs-me><p><strong>You:</strong> '
            + html.escape(item.needs_me_sentence) + '</p></section>')


def item_eta_text(item: list_records.ListItem | list_records.ListSummary, today: datetime) -> str:
    """Show the item's ETA in the top-priority band or Org chart."""
    eta = the_list.working_eta(item.eta) if item.state is list_records.ItemState.WORKING else item.eta
    return "—" if list_records.ItemMark.PAUSED in item.marks else eta_cell_text(eta, today)


def shows_eta(item: list_records.ListItem, eta: list_records.Eta, *, scheduled: bool) -> bool:
    """Show the ETA for active or scheduled work."""
    if list_records.ItemMark.PAUSED in item.marks:
        return False
    working = item.state is list_records.ItemState.WORKING
    if isinstance(eta, list_records.EtaStatus):
        return working
    return working or scheduled


def eta_sort_value(eta: list_records.Eta, today: datetime, *, timed: bool) -> tuple[int, float | str]:
    """Sort times first, then other ETA words, then the dashes."""
    if not timed:
        return (2, "")
    due = the_list.eta_due(eta)
    return (0, due.timestamp()) if due is not None else (1, eta_text(eta, today).casefold())


def item_card_href(entry: ListRecord) -> str:
    return html.escape(item_links.item_target(entry.keeper, entry.item).fragment())


def list_item_link(keeper: staff.StaffId, number: int, found: list_records.ListItem | list_records.ListSummary | None,
                   words: str = "") -> str:
    """Link an item number and its words to the item card; a missing item says so."""
    if found is None:
        return (f'<a data-list-linked-card aria-haspopup="dialog" href="{html.escape(item_link(keeper, number))}">'
                + f'#{number} not found</a>')
    return (f'<a data-list-linked-card aria-haspopup="dialog" href="{html.escape(item_links.item_target(keeper, found).fragment())}">'
            + f'#{number} {html.escape(words or found.title)}</a>')


def titled_item_link(entry: ListRecord) -> str:
    return (f'<a class="list-top-link" data-record-jump href="{item_card_href(entry)}">'
            f'#{entry.item.number} {html.escape(entry.item.title)}</a>')


@dataclass(frozen=True)
class ListFormRequestPrefix:
    """Identify the form and the item state and recipients it signs."""

    nonce: str
    seen_update: list_records.UnreadUpdate | list_records.NoUnreadUpdate
    recipient: list_records.FeedbackRecipient = list_records.LegacyFeedbackRecipient.KEEPER
    repair: list_records.RepairRevision | list_records.NoRepairRevision = list_records.NoRepairRevision.ABSENT
    ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
    priority: SignedPriority = NoSignedPriority.ABSENT
    priority_producer: list_records.FeedbackRecipient = list_records.LegacyFeedbackRecipient.KEEPER
    shown_replies: str = ""

    @classmethod
    def parse(cls, request: str) -> tuple[ListFormRequestPrefix, str]:
        """Read the signed prefix and its optional retry suffix."""
        match = re.fullmatch(r"(?P<nonce>[a-f0-9]{32})(?P<update>[a-f0-9]{64})?" +
                             r"(?::(?P<shown_replies>[a-f0-9]{64}))?" +
                             r"(?:!(?P<repair>[a-f0-9]{64}))?(?:@(?P<ask>[a-f0-9]{64}))?" +
                             r"(?:\^(?P<priority>[a-f0-9]{32}|legacy)(?::(?P<priority_producer>[^~.\s]+))?)?" +
                             r"(?:~(?P<escaped>\.)?(?P<recipient>[^.\s]+))?" +
                             r"(?P<retry>\.[a-f0-9]{32})?", request)
        if match is None:
            raise question_record.AnswerRefused("the List request does not match this page")
        fingerprint = match["update"]
        recipient: list_records.FeedbackRecipient = list_records.LegacyFeedbackRecipient.KEEPER
        if value := match["recipient"]:
            try:
                recipient = list_records.staff_id(unquote(value) if match["escaped"] else value, "producer")
            except list_records.ListError as error:
                raise question_record.AnswerRefused("the List request does not match this page") from error
        update = list_records.UnreadUpdate(fingerprint) if fingerprint else list_records.NoUnreadUpdate.ABSENT
        repair = list_records.RepairRevision(match["repair"]) if match["repair"] else list_records.NoRepairRevision.ABSENT
        ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
        if value := match["ask"]:
            ask_signature = the_list.ListQuestionSignature(value)
        priority = staff.read_priority_revision(match["priority"]) if match["priority"] else NoSignedPriority.ABSENT
        priority_producer = recipient
        if value := match["priority_producer"]:
            try:
                priority_producer = list_records.staff_id(unquote(value), "producer")
            except list_records.ListError as error:
                raise question_record.AnswerRefused("the List request does not match this page") from error
        return cls(match["nonce"], update, recipient, repair, ask_signature, priority, priority_producer,
                   match["shown_replies"] or ""), match["retry"] or ""

    def format(self) -> str:
        update = self.seen_update
        unread = update.fingerprint if isinstance(update, list_records.UnreadUpdate) else ""
        repair = "!" + self.repair.digest if isinstance(self.repair, list_records.RepairRevision) else ""
        linked = ":" + self.shown_replies if self.shown_replies else ""
        prefix = self.nonce + unread + linked + repair
        if isinstance(self.ask_signature, str):
            prefix += "@" + self.ask_signature
        if self.priority is not NoSignedPriority.ABSENT:
            prefix += f"^{self.priority}"
            if self.priority_producer is not list_records.LegacyFeedbackRecipient.KEEPER and self.priority_producer != self.recipient:
                producer = quote(self.priority_producer, safe="").replace(".", "%2E").replace("~", "%7E")
                prefix += ":" + producer
        if self.recipient is list_records.LegacyFeedbackRecipient.KEEPER:
            return prefix
        recipient = self.recipient
        # Keep the retry suffix separate from the recipient.
        if "." in recipient or any(char.isspace() for char in recipient):
            recipient = "." + quote(recipient, safe="").replace(".", "%2E")
        return f"{prefix}~{recipient}"


def signed_token(secret: str, keeper: str, identity: str, prefix: str) -> str:
    def sign(value: str) -> str:
        return hmac.new(secret.encode(), f"list:{keeper}:{identity}:{value}".encode(), hashlib.sha256).hexdigest()

    token = sign(prefix)
    form_nonce.record_signature(prefix, token, sign)
    return token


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
                        priority: SignedPriority = NoSignedPriority.ABSENT, change_read: str = '',
                        words_recipient: staff.StaffId | None = None) -> tuple[str, str]:
    request = ListFormRequestPrefix(form_nonce.take(), the_list.unread_update(entry.item),
                                    words_recipient or feedback_recipient(entry.item), entry.item.repair_revision, ask_signature,
                                    priority, entry.item.producer, shown_replies_digest(change_read)).format()
    return request, signed_token(secret, entry.keeper, entry.item.id, request)


class SignedTagRequest(TypedDict):
    request: str
    token: str
    change_read: str


def signed_tag_request(root: Path, keeper: staff.StaffId, identity: str) -> SignedTagRequest:
    item = list_records.load(keeper, identity)
    if item.state == list_records.ItemState.CLOSED:
        raise ValueError("the List item is closed")
    changes = item_changes(ListRecord(keeper, item),
                           review_page.read_linked_changes(root, set(item.reviews), staff.snapshot(), zone=user_zone()))
    change_read = unread_item_replies(item, changes).read_data()
    request, token = signed_item_request(ListRecord(keeper, item), form_secret(root), change_read=change_read)
    return {"request": request, "token": token, "change_read": change_read}


def signed_form_fields(entry: ListRecord, secret: str, *,
                       ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT,
                       priority: SignedPriority = NoSignedPriority.ABSENT, change_read: str = '',
                       words_recipient: staff.StaffId | None = None) -> str:
    request, token = signed_item_request(entry, secret, ask_signature=ask_signature, priority=priority,
                                         change_read=change_read, words_recipient=words_recipient)
    fields = {"keeper": entry.keeper, "id": entry.item.id, "request": request, "token": token}
    if change_read:
        fields["change_read"] = change_read
    return ''.join(f'<input type="hidden" name="{name}" value="{html.escape(value, quote=True)}">'
                   for name, value in fields.items())


def feedback_recipient(item: list_records.ListItem) -> staff.StaffId:
    if (the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY
            and not isinstance(item.owner, list_records.UnassignedOwner)):
        return item.owner
    return item.producer

def unconfirmed_list_words(item: list_records.ListItem) -> Iterable[tuple[str, list_records.PageFeedback]]:
    """Find each action request and its words that still need confirmation."""
    for notice in the_list.feedback_requests(item).values():
        if isinstance(notice.priority, list_records.PriorityWordsRequest) and notice.priority.save is list_records.PriorityWordsSave.NOT_SAVED:
            continue
        if notice.automatic_message or notice.state == "sent" and not notice.action_words_unconfirmed:
            continue
        if notice.carries_action_words or notice.typed_words and notice.action != "action-words":
            yield notice.request, notice
        elif notice.action == "action-words":
            yield notice.request.removesuffix("-words"), notice


def list_words_with_retry(item: list_records.ListItem
                          ) -> Iterable[tuple[str, ListFormRequestPrefix, list_records.PageFeedback]]:
    """Find the unconfirmed words that get a Retry button. A request that no List form made gets none."""
    for request, notice in unconfirmed_list_words(item):
        try:
            prefix, _ = ListFormRequestPrefix.parse(request)
        except question_record.AnswerRefused:
            continue
        yield request, prefix, notice


def saved_words_retry_source(entry: ListRecord, secret: str) -> str:
    """Let the card find saved words without reading Go records for every row."""
    item = entry.item
    requests = [request for request, _ in unconfirmed_list_words(item)]
    requests.extend(ask.ask_id for ask in item.asks if ask.go_id)
    restriction = ""
    if item.state is list_records.ItemState.CLOSED:
        if not requests:
            return ''
        restriction = f' data-works-retry-requests="{html.escape(" ".join(requests), quote=True)}"'
    elif not requests and not any(notice.typed_words and notice.action == "tell"
                                  for notice in the_list.feedback_requests(item).values()):
        return ''
    return f'<template data-saved-words-retries{restriction}>' + signed_form_fields(entry, secret) + '</template>'


def schedule_fields(entry: ListRecord, schedule: DisplayedSchedule,
                    members: staff.StaffSnapshot, key: str, zone: ZoneInfo) -> str:
    owner = html.escape(owner_name(members, entry.item.owner))
    producer = html.escape(owner_name(members, entry.item.producer))
    attributes = f' data-revision="{list_records.schedule_revision(entry.item.schedule)}"'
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
    if isinstance(schedule, list_records.ScheduledRun):
        start = schedule.start.astimezone(zone).strftime("%Y-%m-%dT%H:%M")
        attributes += f' data-start="{start}"'
        words = schedule.words
    return (f'<div class="list-schedule-fields schedule-fields" data-schedule-fields{attributes}>'
            + f'<label for="schedule-words-{key}">At that time, do this</label>'
            + f'<textarea id="schedule-words-{key}" rows="3" data-schedule-words {pasted_image.ATTRIBUTE}="schedule-words-{key}">'
            + html.escape(words) + '</textarea>'
            + f'<small>Goes to {owner}, the owner. A copy goes to {producer}, the producer.</small>'
            + schedule_controls.repeat_fields(f"repeat-{key}") + '</div>')


def top_button(mark: TopPriorityMark) -> str:
    """Render the priority button of an item panel."""
    if mark is TopPriorityMark.TOP_ITEM:
        return '<button name="action" value="clear-top">Clear top priority</button>'
    return '<button name="action" value="top">Make top priority</button>' if mark is TopPriorityMark.MAKE_TOP else ''


class SuggestedAction(StrEnum):
    WORKS = "works"
    MARK_READ = "read"
    NONE = ""


def suggested_action(state: list_records.ItemState, *, works_shown: bool, unread: bool) -> SuggestedAction:
    """Choose the action to highlight on an open item."""
    if state is list_records.ItemState.DELIVERED and works_shown:
        return SuggestedAction.WORKS
    if unread and state is not list_records.ItemState.CLOSED:
        return SuggestedAction.MARK_READ
    return SuggestedAction.NONE


def mark_read_button(suggestion: SuggestedAction, *, tooltip: str = '') -> str:
    highlight = 'data-suggested ' if suggestion is SuggestedAction.MARK_READ else ''
    return f'<button {tooltip}{highlight}name="action" value="read">Mark read</button>'


def verdict_buttons(entry: ListRecord, members: staff.StaffSnapshot, *, works_shown: bool,
                    suggested: bool = False) -> str:
    works = (page_frame.verdict_button(page_frame.VerdictItemType.LIST_REPAIR, page_frame.VerdictAction.WORKS,
                                      receiver=page_frame.SendWithoutName.SAVE_ONLY, suggested=suggested)
             if works_shown else '')
    item = entry.item
    producer = owner_name(members, item.producer)
    if isinstance(item.owner, list_records.UnassignedOwner) and list_records.item_type(item) is list_records.ItemType.BUG:
        receivers = producer
    else:
        receivers = " and ".join(dict.fromkeys((owner_name(members, item.owner), producer)))
    not_fixed = page_frame.verdict_button(page_frame.VerdictItemType.LIST_REPAIR, page_frame.VerdictAction.NOT_FIXED,
                                         receiver=page_frame.SendTo(receivers))
    return works + not_fixed


def repair_buttons(entry: ListRecord, members: staff.StaffSnapshot, *, repaired: bool,
                   suggested: bool = False) -> str:
    buttons = verdict_buttons(entry, members, works_shown=repaired, suggested=suggested)
    return f'<div class="list-actions list-repair-actions"{"" if repaired else " hidden"}>{buttons}</div>'


MARK_READ_CLOSES_QUESTION = "Mark read closes this question."
CLOSED_ITEM_TEXT = {
    ListChip.CLOSED: "This item is closed.",
    ListChip.ANSWERING: "This item was closed and has an open question.",
    ListChip.ANSWERED: "This item was closed and has a new answer.",
}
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


def work_item_menu(entry: ListRecord, members: staff.StaffSnapshot, *, definition: workflow.Definition) -> str:
    """Offer the permitted changes of type on this item."""
    item = entry.item
    targets = the_list.turn_targets(item)
    if not targets and not is_question(item):
        return ""
    turn = new_model(entry.keeper)
    if turn:
        if not targets:
            return ""
    else:
        answered = the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY and (
            any(isinstance(exchange.answer, list_exchange.ExchangeAnswer) for exchange in the_list.question_item_exchanges(item))
            or any(isinstance(question.answer, question_record.Answer) for question in item.questions))
        if not answered:
            return ""
    choices = ""
    for kind, line in WORK_ITEM_LINES.items():
        if turn and kind.value not in targets:
            continue
        action = f'value="turn-into" data-target="{kind.value}"' if turn else f'value="{work_item_action(kind)}"'
        word = kind.value if kind is the_list.WorkItemKind.EFFICIENCY else definition.word(list_records.ItemType(kind.value))
        choices += f'<button role="menuitem" name="action" {action}><b>{html.escape(word)}</b><span>{html.escape(line)}</span></button>'
    if not turn or list_records.ItemType.TASK in targets:
        routing = the_list.task_choices(members)
        data = json.dumps({"recipients": routing["recipients"], "assignees": routing["assignees"],
                           "owner": item.owner, "ownerName": owner_name(members, item.owner),
                           "producer": {"id": item.producer, "name": owner_name(members, item.producer)}})
        task_label = html.escape(definition.word(list_records.ItemType.TASK))
        task = 'value="turn-into" data-target="Task"' if turn else f'value="{work_item_action(the_list.WorkItemKind.TASK)}"'
        choices += ('<button type="button" role="menuitem" data-task-choice aria-expanded="false">'
                    + f'<b>{task_label}</b><span>Assign work to someone.</span></button>'
                    + f'<div data-task-assignment data-new-item-draft data-routing="{html.escape(data)}" hidden>'
                    + f'<button type="submit" name="action" {task}>Make it a {task_label}</button></div>')
    if turn and list_records.ItemType.PLAN in targets:
        choices += ('<button role="menuitem" name="action" value="turn-into" data-target="Plan">'
                    + f'<b>{html.escape(definition.word(list_records.ItemType.PLAN))}</b>'
                    + '<span>Write the plan document first, then approve it.</span></button>')
    label = "Turn into" if turn else "Make it a work item"
    return ('<div class="work-item-menu" data-work-item-menu>'
            + '<button type="button" aria-haspopup="menu" aria-expanded="false" data-work-item-toggle>'
            + f'{label} ▾</button><div role="menu" popover="manual" hidden>'
            + f'<p>Item {item.number} keeps its number and your words.</p>{choices}</div></div>')


FEEDBACK_FORM = '<form method="post" data-feedback-form onsubmit="return false"'
CLOSE_ITEM_BUTTON = '<button name="action" value="remove">Close item</button>'


def delivered_study(entry: ListRecord) -> bool:
    return (entry.item.state is list_records.ItemState.DELIVERED
            and list_records.item_type(entry.item) in list_workflows.STUDY_TYPES and new_model(entry.keeper))


def work_buttons(entry: ListRecord) -> str:
    item = entry.item
    if (item.state not in (list_records.ItemState.NEW, list_records.ItemState.QUEUED)
            or not the_list.allows_work_buttons(entry.keeper, item)):
        return ""
    buttons = ""
    if not isinstance(item.owner, list_records.UnassignedOwner):
        buttons = '<button name="action" value="work-on-now">Work on now</button>'
        if item.state is list_records.ItemState.NEW:
            buttons += '<button name="action" value="add-to-queue">Add to queue</button>'
    return buttons


def mockup_setting(entry: ListRecord) -> str:
    item = entry.item
    if (item.state is not list_records.ItemState.NEW
            or not isinstance(item.design, (list_records.DesignNeeded, list_records.DesignStarted, list_records.DesignSkipped))
            or not the_list.allows_work_buttons(entry.keeper, item)):
        return ""
    selected = "none" if isinstance(item.design, list_records.DesignSkipped) else "first"
    chips = ""
    for choice, label in (("first", "Mockup first"), ("none", "No mockup")):
        action = 'type="button"' if choice == selected else 'name="action" value="choose-mockup"'
        pressed = str(choice == selected).lower()
        chips += f'<button {action} data-choice="{choice}" aria-pressed="{pressed}">{label}</button>'
    return record_table.labelled_chip_row("Mockup", chips, chip_classes="mockup-setting")


def unpause_button(item: list_records.ListItem) -> str:
    return ('<button name="action" value="unpause">Unpause</button>'
            if list_records.ItemMark.PAUSED in item.marks else "")


def feedback_form(entry: ListRecord, secret: str, *, members: staff.StaffSnapshot, parking_label: str,
                  schedule: DisplayedSchedule, today: datetime, routing: the_list.ListQuestionRouting,
                  unread_answers: frozenset[list_records.UnreadAnswerId],
                  mark: TopPriorityMark = TopPriorityMark.HIDDEN, change_read: str = '',
                  definition: workflow.Definition, approval_buttons: str = '', approval_status: str = '') -> str:
    question = the_list.question_item(entry.item) is not list_records.NoQuestionItem.ORDINARY
    menu = work_item_menu(entry, members, definition=definition)
    unread = (bool(change_read or unread_answers) or list_records.ItemMark.NEW_ANSWER in entry.item.marks
              or isinstance(entry.item.unread_at, datetime))
    route = routing.ask_receiver(entry.keeper, entry.item, unread_answers, shown_linked_answer=bool(change_read))
    words_recipient = route.identity if route.followup else feedback_recipient(entry.item)
    recipient_name = route.name if route.followup else owner_name(members, words_recipient)
    can_read = (the_list.question_can_mark_read(entry.item, unread_answers, shown_linked_answer=bool(change_read))
                if question else unread)
    if (route.followup and can_read and entry.item.state is list_records.ItemState.ANSWERED
            and list_records.ItemMark.NEEDS_ME not in entry.item.marks):
        suggestion = suggested_action(entry.item.state, works_shown=False, unread=unread)
        receiver = html.escape(recipient_name, quote=True)
        field = "words-" + entry.key.replace("/", "-")
        ask = page_frame.send_button(review_page.ASK_FOLLOW_UP_LABEL, page_frame.SendTo(route.name),
                                     'name="action" value="question" data-followup disabled')
        tell = page_frame.send_button("Tell", page_frame.SendTo(recipient_name),
                                      'name="action" value="tell" disabled', show_receiver=True)
        tooltip = (f'aria-description="{MARK_READ_CLOSES_QUESTION}" '
                   if entry.item.question_kind is list_records.QuestionItemKind.FROM_NATE
                   and entry.item.state is list_records.ItemState.ANSWERED else "")
        return (FEEDBACK_FORM + f' data-question-read data-read-receiver="{receiver}">'
                + signed_form_fields(entry, secret, ask_signature=route.signature, change_read=change_read,
                                     words_recipient=words_recipient)
                + '<input type="hidden" name="until" value="">'
                + review_page.words_field(field, "words", 4).replace('<textarea', '<div class="list-composer"><textarea', 1)
                + page_frame.SAVE_WAIT + '<div class="list-composer-bar"><div class="list-tell"><span role="status" data-send-status hidden></span>'
                + ask + mark_read_button(suggestion, tooltip=tooltip) + tell
                + (CLOSE_ITEM_BUTTON if the_list.is_refusal_question(entry.item) else '')
                + menu + '</div></div></div></form>')
    bug = list_records.item_type(entry.item) is list_records.ItemType.BUG
    study = delivered_study(entry)
    has_report = not study and isinstance(list_records.ask_report(entry.item), list_records.ListReport)
    repaired = has_report and entry.item.state is list_records.ItemState.DELIVERED
    works_shown = bug or repaired
    suggestion = suggested_action(entry.item.state, works_shown=works_shown, unread=unread and can_read)
    read = mark_read_button(suggestion) if can_read else ''
    top = top_button(mark)
    key = html.escape(entry.key.replace('/', '-'), quote=True)
    scheduled = not isinstance(schedule, list_records.NoSchedule)
    label = html.escape(schedule_label(schedule, today))
    parked = '' if parking_label or scheduled else ' hidden'
    note = label if scheduled else ('Parked until ' + parking_label if parking_label else '')
    picker_label = "Edit schedule" if scheduled else "Park"
    start_now = ('<button name="action" value="start-now">Start now</button>'
                 if isinstance(schedule, (list_records.ScheduledRun, UpcomingSeriesRun)) else '')
    zone = user_zone()
    # A Working repeat needs the scope choices for Close item.
    if (entry.item.state is list_records.ItemState.WORKING
            and isinstance(entry.item.schedule, list_records.ScheduledSeries) and new_model(entry.keeper)):
        schedule = schedule_display(replace(entry.item, state=list_records.ItemState.SCHEDULED))
    schedule_editor = ('' if question else '<template data-schedule-template>'
                       + schedule_fields(entry, schedule, members, key, zone) + '</template>')
    words_label = html.escape(f"Your words for {recipient_name} about this item", quote=True)
    close = ''
    if bug:
        close = verdict_buttons(entry, members, works_shown=True, suggested=suggestion is SuggestedAction.WORKS)
    elif entry.item.state is not list_records.ItemState.CLOSED and (
            study or entry.item.question_kind is list_records.NoQuestionItem.ORDINARY or the_list.is_refusal_question(entry.item)):
        close = CLOSE_ITEM_BUTTON
    repair = ''
    if has_report and not bug:
        if repaired:
            words_label = "Your words about this repair"
        repair = repair_buttons(entry, members, repaired=repaired, suggested=suggestion is SuggestedAction.WORKS)
    ask = ''
    ask_signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
    if not scheduled:
        ask_signature = route.signature
        split = entry.item.question_kind is not list_records.NoQuestionItem.ORDINARY and route.name != recipient_name
        if split:
            words_label = "Your words"
        label = review_page.ASK_FOLLOW_UP_LABEL if route.followup else "Ask" if split else "Ask question"
        attributes = 'name="action" value="question" disabled'
        if route.followup:
            attributes += ' data-followup'
        ask = page_frame.send_button(label, page_frame.SendTo(route.name), attributes, show_receiver=split)
    producer = members.by_id(entry.item.producer) if mark is TopPriorityMark.TOP_ITEM else None
    priority = producer.top_item if producer is not None else staff.NoTopItem()
    revision = priority.revision if isinstance(priority, staff.TopItem) else NoSignedPriority.ABSENT
    hidden = signed_form_fields(entry, secret, ask_signature=ask_signature, priority=revision,
                                change_read=change_read, words_recipient=words_recipient)
    tell = page_frame.send_button("Tell", page_frame.SendTo(recipient_name),
                                  'name="action" value="tell" disabled', show_receiver=True)
    studio_question = ' data-studio-question' if entry.item.question_kind is not list_records.NoQuestionItem.ORDINARY else ''
    read_receiver = f' data-read-receiver="{html.escape(recipient_name, quote=True)}"' if question else ''
    bug_verdicts = ' data-bug-verdicts' if bug else ''
    # List 1088: the text box and every button of the item are one box; the buttons sit in its bottom bar.
    return (FEEDBACK_FORM + studio_question + read_receiver + bug_verdicts + '>' + hidden
            + mockup_setting(entry) + '<div class="list-composer">'
            + f'<textarea name="words" id="words-{key}" rows="4" {pasted_image.ATTRIBUTE}="words-{key}" '
            + f'placeholder="{words_label}" aria-label="{words_label}"></textarea>' + page_frame.SAVE_WAIT
            + '<div class="list-composer-bar"><div class="list-actions">' + (approval_buttons or work_buttons(entry))
            + close + read + top + unpause_button(entry.item)
            + f'<div class="list-parking-actions"><p data-parked-detail{parked}>{note}</p>{start_now}'
            + f'<button name="action" value="unpark" id="unpark-{key}"{parked}>Unpark</button>'
            + f'<div class="list-park"{" data-park-only" if question else ""}>' + record_table.park_control(
                picker_label, field="until", action="action", value="park", identity="park-" + key,
                allow_delivery=not the_list.is_refusal_question(entry.item))
            + '</div></div></div>'
            + '<div class="list-tell">'
            + (f'<span role="status" data-plan-running>{html.escape(approval_status)}</span>' if approval_status else '')
            + '<span role="status" data-send-status hidden></span>'
            + ask + tell + menu + '</div></div></div>' + repair + schedule_editor + '</form>')


def review_card_url(review: review_items.ReviewItem) -> str:
    path = review_actions.studio_card_url(review.key)
    return path + '&' + urlencode({'list-copy': review_page.list_review_copy(review)})


def review_card_link(review: review_items.ReviewItem, label: str) -> str:
    url = html.escape(review_card_url(review), quote=True)
    return f'<a href="{url}" data-list-review-card="" aria-haspopup="dialog">{html.escape(label)}</a>'


def removed_proposal(key: str) -> bool:
    """A Proposal whose file is gone waits for nobody."""
    kind, _, value = key.partition("/")
    path = Path(value)
    return kind == "proposal" and path.is_absolute() and path.parent.is_dir() and not path.exists()


def review_summary(item: list_records.ListItem, reviews: Mapping[str, review_items.ReviewItem], today: datetime, *,
                   change_keys: frozenset[str] = NO_CHANGE_KEYS) -> str:
    """Describe the current turn for the linked reviews without storing their states."""
    keys = tuple(key for key in linked_review_keys(item) if key not in change_keys)
    return review_keys_summary(keys, reviews, today, closed=item.state is list_records.ItemState.CLOSED)


def review_keys_summary(keys: Sequence[str], reviews: Mapping[str, review_items.ReviewItem], today: datetime, *,
                        closed: bool) -> str:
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
    elif any(key not in reviews and not removed_proposal(key) for key in keys):
        text = REVIEW_UNAVAILABLE
    else:
        text = REVIEWS_DONE if closed else REVIEWS_DONE + " — decide: close, keep or park"
    destinations = tuple(review for review in linked if review.type in review_page.TYPES)
    return review_card_link(destinations[0], text) if len(destinations) == 1 else text


def review_card(identity: str, reviews: Mapping[str, review_items.ReviewItem]) -> str:
    """Link the shown ID only when the Review page contains its card type."""
    if identity not in reviews:
        return html.escape(identity)
    review = reviews[identity]
    if review.type not in review_page.TYPES:
        return html.escape(review.id)
    return review_card_link(review, review.id)


NO_FAILED_QUESTIONS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class NewItemReasons:
    """How a card shows the waiting reasons that New item saved. Each reason names the agent that nate sent the item to.

    The line that names who will answer replaces each of them. Else a report shows the present agent of its orders.
    """
    saved: frozenset[str] = frozenset()
    line_shown: bool = False
    by_record: Mapping[str, str] = field(default_factory=dict[str, str])


SAVED_REASONS = NewItemReasons()


def open_question_recipients(entry: ListRecord, *, newest_first: bool = False) -> tuple[staff.StaffId, ...]:
    """Return the recipient of each open List question one time."""
    active = the_list.active_questions(entry.item)
    questions = reversed(active) if newest_first else active
    return tuple(dict.fromkeys(question.recipient_id(entry.keeper) for question in questions if question.answer is None))


def waiting_note(entry: ListRecord, names: staff_names.StaffNames, *, hidden: bool = False) -> str:
    item = entry.item
    notes: dict[str, str] = {}
    agent = the_list.new_item_question_agent(item, entry.keeper, names.members)
    if agent is not None and agent not in open_question_recipients(entry):
        notes[agent] = f"{names.html(agent, owner_name(names.members, agent))} will answer."
    for question in the_list.active_questions(item):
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


def closed_note(item: list_records.ListItem, names: staff_names.StaffNames, zone: tzinfo | None, *, unread: bool) -> str:
    """List 1149: an open Closed item says who closed it and when, in the place of the buttons of an open item."""
    close = next((change for change in reversed(item.log)
                  if isinstance(change.what, list_records.FieldChange) and change.what.action == "Closed"), None)
    moment = item.closed if isinstance(item.closed, datetime) else close.time if close else None
    text = CLOSED_ITEM_TEXT[closed_chip(the_list.has_open_question(item), unread)]
    if close and moment:
        name = ("nate" if close.source in list_records.PAGE_SOURCES
                else names.html(close.source, owner_name(names.members, staff.StaffId(close.source))))
        local = moment.astimezone(zone)
        text += f" {name} closed it on {local:%b} {local.day} at {local:%H:%M %Z}."
    return f'<p data-closed-note>{text}</p>'


def producer_answering_note(names: staff_names.StaffNames) -> str:
    label = names.role_label("producer", FIELD_LABELS["producer"])
    return f'<small data-open-question-note>{label} answering</small>'


def question_answering_note(entry: ListRecord, names: staff_names.StaffNames, *, followup: bool | None = None) -> str:
    item = entry.item
    if item.state is list_records.ItemState.CLOSED:
        agents = open_question_recipients(entry)
    elif item.conversation is not None and item.conversation.membership() is list_exchange.ConversationMembership.WAITING:
        agent = the_list.new_item_question_agent(item, entry.keeper, names.members)
        agents = ((staff.StaffId(item.conversation.turn),) if agent is None
                  else tuple(dict.fromkeys((agent, *open_question_recipients(entry)))))
    else:
        agents = ()
    if agents:
        labels = ", ".join(names.html(agent, owner_name(names.members, agent)) for agent in agents)
        return f'<small data-open-question-note>{labels} answering</small>'
    if followup is None:
        followup = the_list.has_open_followup(item)
    if item.question_kind is not list_records.QuestionItemKind.TO_NATE and not followup:
        return producer_answering_note(names)
    recipients = {names.html(recipient, owner_name(names.members, recipient)): None
                  for question in the_list.active_questions(item) if question.answer is None
                  for recipient in (question.recipient_id(entry.keeper),)}
    for exchange in the_list.question_item_exchanges(item):
        if (exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
                and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN):
            actor = exchange.answerer
            label = (html.escape(actor.name) if isinstance(actor, list_exchange.RecordedAnswerer)
                     else names.html(actor, owner_name(names.members, staff.StaffId(actor))))
            recipients[label] = None
    labels = ", ".join(recipients)
    return f'<small data-open-question-note>{labels} answering</small>' if labels else producer_answering_note(names)


def notice_failures(notices: Iterable[list_records.PageFeedback]) -> dict[staff.StaffId, str]:
    """Use the same missing recipients for the row and the saved words lookup."""
    missing: dict[staff.StaffId, str] = {}
    missing_words: set[staff.StaffId] = set()
    for notice in notices:
        # Each saved request has its own receipt for the user's words.
        for person in notice.confirmed_recipients:
            if person not in missing_words:
                _ = missing.pop(person, None)
        # An older Tell has no typed_words. A later message that arrives clears its names from the row.
        # The server still sends each failed Tell again.
        if notice.has_user_words or notice.goes_to_producer and notice.action != "tell":
            missing_words.update(notice.failed_recipients)
        names = dict(notice.recipient_names)
        for person in notice.failed_recipients:
            missing[person] = names.get(person, missing.get(person, staff.NAME_UNAVAILABLE))
    return missing


def choice_failure_line(people: Iterable[staff.StaffId], names: staff_names.StaffNames,
                        saved: Mapping[staff.StaffId, str]) -> str:
    recipients = [recipient_name(person, names.members, saved.get(person, staff.NAME_UNAVAILABLE))
                  for person in dict.fromkeys(people)]
    if not recipients:
        return ""
    missing = html.escape(", ".join(recipients))
    return f'<small data-choice-failure role="alert" data-missing="{html.escape(json.dumps(recipients))}">Not sent to {missing}.</small>'


def feedback_notice_html(feedback: tuple[str, str, str], names: staff_names.StaffNames, today: datetime) -> str:
    sent, recipient_id, alerted_to = feedback
    if not sent and not alerted_to:
        return ""
    alert = names.html(alerted_to) + " told" if alerted_to else "no showrunner for alert"
    if sent:
        recipient = names.html(recipient_id, owner_name(names.members, staff.StaffId(recipient_id)))
        alert = "not sent to " + recipient + "; " + alert + ", " + html.escape(list_time(datetime.fromisoformat(sent), today))
    return '<small data-feedback-notice>' + alert + '</small>'


def words_note(entry: ListRecord, names: staff_names.StaffNames, today: datetime) -> str:
    """List 680: name who has nate's delivered Tell words, and since when, until that person writes."""
    tell = the_list.delivered_tell(entry.item)
    if tell is None:
        return ""
    recipient = tell.feedback.recipient_id(entry.keeper)
    confirmed = tell.feedback.confirmed_recipients
    if confirmed and recipient not in confirmed:
        # The recipient left the staff, so the words went to the producer.
        recipient = confirmed[-1]
    return (f'<small data-words-note>{names.html(recipient, owner_name(names.members, recipient))} has your words since '
            + time_html(tell.since, today) + '</small>')


def question_time_html(stamp: str, today: datetime) -> str:
    return time_html(datetime.fromisoformat(stamp), today)


def nate_question_heading(stamp: str, today: datetime) -> str:
    return f'<h3>Question from nate · {question_time_html(stamp, today)}</h3>'


def question_answerer(record: ListRecord, question: question_record.Question) -> staff.StaffId:
    """List 2495: the source of the newest answer entry, or the question recipient."""
    entries = [change for change in record.item.log if isinstance(change.what, list_records.QuestionAnswered)
               and change.what.question_id == question.question_id]
    return (staff.StaffId(the_list.source_without_clock(entries[-1].source)) if entries
            else question.recipient_id(record.keeper))


def question_panel_card(record: ListRecord, question: question_record.Question, today: datetime,
                        names: staff_names.StaffNames, answer_links: AnswerLinks | None, *,
                        pending: bool = False, unread: bool = False, show_question: bool = True) -> str:
    identity = html.escape(question.question_id)
    body = f'<section class="page-question" data-question="{identity}">'
    if show_question:
        shown, = the_list.shown_questions(record.item, (question,))
        words = question_text_html(shown.words, answer_links)
        if record.item.question_kind is list_records.QuestionItemKind.TO_NATE:
            body += nate_question_heading(question.asked_at, today)
            if pending:
                body += '<p>waiting for an answer</p>'
        else:
            waiting = " — waiting for an answer" if pending else ""
            body += f'<h3>Question{waiting}</h3>' + question_time_html(question.asked_at, today)
        body += f'<p>{words}</p>'
    if question.answer is not None:
        marker = ' <span class="question-unread">Unread</span>' if unread else ''
        body += (f'<h3>Answer from {source_label_html(question_answerer(record, question), names)}{marker}</h3>'
                 + question_time_html(question.answer.answered_at, today) + answer_html(question.answer.text, answer_links))
    return body + '</section>'


def panel_questions(record: ListRecord, questions: Iterable[question_record.Question], today: datetime,
                    unread_answers: frozenset[list_records.UnreadAnswerId],
                    names: staff_names.StaffNames,
                    failed: frozenset[str] = NO_FAILED_QUESTIONS, *, answer_links: AnswerLinks,
                    unread_only: bool = False, show_unread: bool = True, show_pending: bool = True) -> str:
    sections: list[str] = []
    for question in questions:
        answer = question.answer
        if answer is None and not show_pending:
            continue
        unread = question.question_id in unread_answers
        if (unread_only and not unread) or (unread and not show_unread):
            continue
        if answer is not None and not unread and record.item.question_kind is list_records.NoQuestionItem.ORDINARY:
            continue
        pending = answer is None and question.question_id not in failed
        sections.append(question_panel_card(record, question, today, names, answer_links, pending=pending, unread=unread))
    return ''.join(sections)


def pending_followup_cards(item: list_records.ListItem, today: datetime, failed: frozenset[str],
                           answer_links: AnswerLinks) -> str:
    return ''.join(
        f'<section class="page-question" data-question="{html.escape(question.question_id, quote=True)}">'
        + nate_question_heading(question.asked_at, today)
        + f'<p>{question_text_html(question.words, answer_links)}</p>'
        + ('<p>waiting for an answer</p>' if question.question_id not in failed else '') + '</section>'
        for question in the_list.shown_questions(item, the_list.active_questions(item)) if question.answer is None)


@dataclass(frozen=True)
class AnswerLinks:
    """Resolve the item and tag links in the texts of one item. An item has no link to itself."""

    keeper: staff.StaffId
    links: ListLinks
    own: int

    def target(self, number: int) -> item_links.ItemLinkTarget | None:
        item = self.links.read(number) if number != self.own else None
        return item_links.item_target(self.keeper, item) if item is not None else None

    @property
    def tags(self) -> frozenset[str]:
        return self.links.tags


class LinkTexts(list[str]):
    """Keep each formatted text that the renderer sends to the link reader."""

    def collect(self, markup: str) -> str:
        if markup:
            self.append(markup)
        return markup


class LogFacts(NamedTuple):
    texts: LinkTexts
    url_candidates: list[list_records.ItemChange]


def prose_markups(entry: ListRecord) -> Iterator[str]:
    """Give the HTML of each text in a card's prose that can contain links."""
    item = entry.item
    if description := the_list.item_description(item):
        yield item_text_html(description, paragraphs=True)
    for question in item.questions:
        yield item_text_html(question.words)
        if question.answer is not None:
            yield item_text_html(question.answer.text)
    for exchange in the_list.displayed_exchanges(item):
        if exchange.source is list_exchange.Source.LIST:
            continue
        texts = LinkTexts()
        for paragraphs in (False, True):
            _ = exchange_question_html(exchange.question, texts.collect, paragraphs=paragraphs)
            if isinstance(exchange.answer, list_exchange.ExchangeAnswer):
                texts.append(item_text_html(exchange.answer.text, paragraphs=paragraphs))
        yield from texts


def field_markups(entry: ListRecord, log: LogFacts) -> Iterator[str]:
    """Give the HTML of each other text on a card or its row that can contain links."""
    item = entry.item
    names = staff_names.StaffNames(staff.StaffSnapshot(()), read_colors=False)
    today = datetime.now(UTC)
    progress = item_progress(item, names, schedule_display(item))
    yield from log.texts
    texts = LinkTexts()
    if not next_step_in_panel(item):
        yield progress.next_step_html()
    _ = progress_fields(item, progress, today, names, workflow.FIXED, texts.collect)
    delivered = the_list.delivered_status_lines(item)
    _ = delivery_html(entry, delivered, texts.collect)
    if not delivered and progress.latest_status:
        yield field_html("latest_status", progress.latest_status, today, names, definition=workflow.FIXED)
    if item.needs_me_sentence:
        yield needs_me_html(item)
        yield item_text_html(needs_me_items.below_title(item.needs_me_sentence, item.title))
    for ask in item.asks:
        _ = ask_fields(ask, "", texts.collect)
        if isinstance(ask.details, list_records.ChoiceDetails):
            yield item_text_html(ask.details.then)
    for question in item.agent_questions:
        _ = agent_question_fields(question, texts.collect)
    for report in list_records.item_reports(item):
        yield review_page.section(report.kind.value, report.words)
    for key in investigation.moved_keys(item):
        history = LinkTexts()
        try:
            sections = investigation_history(entry, key, today, names, [], history.collect, SAVED_REASONS, show_report=False)
        except (AttributeError, KeyError, TypeError, ValueError):
            # The open card reports the damage. Keep the other records in the index.
            continue
        yield from sections
        yield from history
    yield from texts
    if item.state is list_records.ItemState.CLOSED:
        for key in linked_review_keys(item):
            try:
                for report in imported_investigation(key):
                    yield from investigation_text(report)
            except ValueError:
                # The index keeps the item. The open card shows the message of the damaged record.
                continue


def facts_log(entry: ListRecord) -> LogFacts:
    """Collect each log field once. Collect both forms of a Task dependency."""
    names = staff_names.StaffNames(staff.StaffSnapshot(()), read_colors=False)
    texts = LinkTexts()
    log = item_log(entry, datetime.now(UTC), names, frozenset(), model="both", link=texts.collect)
    return LogFacts(texts, log.url_candidates)


def prose_references(entry: ListRecord, log: LogFacts) -> tuple[list[int], list[str]]:
    markups = (*prose_markups(entry), *field_markups(entry, log))
    return (sorted({number for markup in markups for number in item_links.reference_numbers(markup)}),
            sorted({tag for markup in markups for tag in item_links.reference_tags(markup)}))


def inline_question_targets(entry: ListRecord, reviews: ReviewRecords | LinkedReviewRead
                            ) -> tuple[item_links.ItemLinkTarget | str, ...]:
    if entry.item.state is list_records.ItemState.CLOSED or not isinstance(reviews, review_page.ReviewCardRecords):
        return ()
    keys = {exchange.source_key for exchange in entry.item.filed_exchanges
            if exchange.source is not list_exchange.Source.LIST
            and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
            and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN}
    return tuple(target for key in sorted(keys) for target in reviews.inline_question_targets(key, entry.key))


def review_answer_targets(entry: ListRecord, reviews: ReviewDisplay, links: AnswerLinks, change_keys: frozenset[str]
                          ) -> tuple[item_links.ItemLinkTarget | str, ...]:
    """Give the items and tags that the texts of a linked review name. The row facts hold only the words of the item record."""
    if entry.item.state is list_records.ItemState.CLOSED or reviews is LinkedReviewRead.AFTER_RENDER:
        return ()
    item = entry.item
    details = [*waiting_reasons(item, reviews, change_keys),
               *_report_review_details(item, reviews, change_keys=change_keys)]
    if (isinstance(report := list_records.ask_report(item), list_records.ListReport)
            and (review := reviews.get(report.evidence_key)) is not None
            and isinstance(review.source, review_items.InvestigationSource)):
        details.append(item_text_html(review.source.record.answer, paragraphs=True))
    return item_links.named_targets(links, sorted({n for text in details for n in item_links.reference_numbers(text)}),
                                    sorted({tag for text in details for tag in item_links.reference_tags(text)}))


def linked_html(markup: str, links: AnswerLinks | None, *,
                location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.STUDIO_DIALOG) -> str:
    """Link the item numbers and tags in the HTML of an item's texts. Each text of an item gets its links here."""
    return item_links.link_html(markup, links, location) if links is not None else markup


def question_text_html(text: str, links: AnswerLinks | None, *, paragraphs: bool = False) -> str:
    return linked_html(item_text_html(text, paragraphs=paragraphs), links)


def exchange_question_html(text: str, link: Callable[[str], str], *, paragraphs: bool = False) -> str:
    """Show a filed question. A refused command stays in the closed Refused command detail."""
    def words(part: str) -> str:
        markup = link(item_text_html(part, paragraphs=paragraphs))
        return markup if paragraphs else f'<p>{markup}</p>'

    if (refused := update_registration.refused_command_text(text, refusal=False)) is None:
        return words(text)
    return ((words(refused.before) if refused.before.strip() else '')
            + page_frame.refused_command_detail(refused.command, tool=refused.tool)
            + (words(refused.after) if refused.after.strip() else ''))


def answer_html(text: str, answer_links: AnswerLinks | None) -> str:
    """Show the answer, then each new item that it names as a link with its title."""
    numbers = new_item_answer.numbers(text)
    if not numbers or answer_links is None:
        return f'<p>{question_text_html(text, answer_links)}</p>'
    keeper, links = answer_links.keeper, answer_links.links
    return (f'<p>{question_text_html(new_item_answer.body(text), answer_links)}</p>'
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
            + list_item_link(entry.keeper, source.number, links.read(source.number), pasted_image.without_images(source.question))
            + f' · answered by {who}{when}</p></section>')


@dataclass(frozen=True)
class QuestionCard:
    """A question card and its rows for the folded Log."""

    markup: str
    time: datetime | None
    keep_visible: bool
    log_rows: tuple[tuple[datetime, str], ...]
    unread: bool = False
    filed_answer: list_records.ReturnedAnswerId | None = None
    has_answer: bool = False
    answer_text: str = ""


def filed_answer_key(identity: list_records.ReturnedAnswerId) -> str:
    return html.escape(json.dumps((identity.source_key, identity.exchange_id)), quote=True)


def filed_exchange_cards(item: list_records.ListItem, today: datetime, names: staff_names.StaffNames,
                         unread_answers: frozenset[list_records.UnreadAnswerId], *,
                         change_keys: frozenset[str] = NO_CHANGE_KEYS,
                         answer_links: AnswerLinks) -> list[QuestionCard]:
    returned = {entry.what.identity: (entry.time, entry.source, entry.what.words)
                for entry in item.log if isinstance(entry.what, list_records.ReturnedAnswer)}
    unshown_replies = set(unread_answers)
    native = item.question_kind is not list_records.NoQuestionItem.ORDINARY
    filing = the_list.item_filing(item)
    cards: list[QuestionCard] = []
    open_cards: set[str] = set()
    link = partial(linked_html, links=answer_links)
    pictures = the_list.question_pictures(item)
    for exchange in the_list.displayed_exchanges(item):
        if exchange.source is list_exchange.Source.LIST or exchange.source_key in change_keys:
            continue
        lines = pictures.get(list_exchange.exchange_message_id(exchange), ()) or images.question_picture_lines(
            exchange.source_key, exchange.exchange_id)
        words = question_record.shown_words(exchange.question, lines)
        asker = names.html(exchange.asker, owner_name(names.members, staff.StaffId(exchange.asker)))
        if (isinstance(filing, new_item_dialog.CommandFiling) and filing.words is new_item_dialog.FilingWords.FILER
                and exchange.exchange_id == "followup:1" and exchange.question == the_list.added_words(item)):
            asker = change_page.command_filer_html(filing.filer, names)
        asked_at = exchange.asked_at if isinstance(exchange.asked_at, datetime) else None
        asked = time_html(asked_at, today) if asked_at is not None else ""
        body = (f'<h3>Question from {asker}{" · " + asked if asked else ""}</h3>'
                + exchange_question_html(words, link))
        row_key = html.escape(f"{exchange.source_key}-{exchange.exchange_id}", quote=True)
        rows: list[tuple[datetime, str]] = []
        if asked_at is not None:
            rows.append((asked_at, log_row(f"{row_key}-asked", asked_at, f" <small>— {asker}</small>"
                                           + exchange_question_html(words, link, paragraphs=True), today,
                                           question="Question")))
        answer = exchange.answer
        if (item.state is not list_records.ItemState.CLOSED and answer is list_exchange.QuestionWithoutAnswer.OPEN
                and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE):
            if exchange.source_key in open_cards:
                continue
            open_cards.add(exchange.source_key)
            key = html.escape(exchange.source_key, quote=True)
            cards.append(QuestionCard(f'<section class="page-question" data-studio-question-card="{key}">'
                                      + body + '<p role="status" data-send-status hidden></p></section>',
                                      asked_at, True, tuple(rows)))
            continue
        identity = list_records.ReturnedAnswerId(exchange.source_key, exchange.exchange_id)
        unread = identity in unread_answers
        answer_key = ''
        newest = asked_at
        filed_answer = None
        pending = (item.question_kind is list_records.QuestionItemKind.TO_NATE
                   and item.state is not list_records.ItemState.CLOSED
                   and exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
                   and answer is list_exchange.QuestionWithoutAnswer.OPEN)
        if pending:
            body += '<p>waiting for an answer</p>'
        missing_time = asked_at is None
        if isinstance(answer, list_exchange.ExchangeAnswer) and (native or unread or identity not in returned):
            unshown_replies.discard(identity)
            answer_key = f' data-filed-answer="{filed_answer_key(identity)}"'
            actor = exchange.answerer
            answerer = html.escape(actor.name) if isinstance(actor, list_exchange.RecordedAnswerer) else names.html(actor, owner_name(names.members, staff.StaffId(actor)))
            answered_at = answer.time if isinstance(answer.time, datetime) else None
            filed_answer = identity
            missing_time |= answered_at is None
            answered = " · " + time_html(answered_at, today) if answered_at is not None else ""
            marker = ' <span class="question-unread">Unread</span>' if unread else ''
            body += f'<h3>Answer from {answerer}{marker}{answered}</h3>' + answer_html(answer.text, answer_links)
            if answered_at is not None:
                newest = answered_at if newest is None else max(newest, answered_at)
                rows.append((answered_at, log_row(f"{row_key}-answered", answered_at,
                                                  question_text_html(answer.text, answer_links, paragraphs=True), today,
                                                  question="Answer", answerer=answerer)))
        cards.append(QuestionCard(f'<section class="page-question"{answer_key}>' + body + '</section>',
                                  newest, pending or missing_time or unread and bool(answer_key), tuple(rows),
                                  unread and bool(answer_key), filed_answer, has_answer=bool(answer_key),
                                  answer_text=answer.text if answer_key and isinstance(answer, list_exchange.ExchangeAnswer) else ""))
    for identity, (stamp, source, words) in returned.items():
        if identity not in unshown_replies:
            continue
        who = the_list.source_without_clock(source)
        answerer = names.html(who, owner_name(names.members, staff.StaffId(who)))
        body = (f'<section class="page-question" data-filed-answer="{filed_answer_key(identity)}">'
                + f'<h3>Answer from {answerer} <span class="question-unread">Unread</span></h3>'
                + time_html(stamp, today) + answer_html(words, answer_links) + '</section>')
        cards.append(QuestionCard(body, stamp, True, (), unread=True, filed_answer=identity, has_answer=True,
                                  answer_text=words))
    return cards


def shown_question_cards(cards: list[QuestionCard]) -> tuple[list[QuestionCard], list[tuple[datetime, str]]]:
    """Show the newest card and each card that needs a reply or Mark read."""
    if not cards:
        return [], []
    newest = max(range(len(cards)), key=lambda index: (cards[index].time is not None, cards[index].time or datetime.min.replace(tzinfo=UTC), index))
    shown = [card for index, card in enumerate(cards) if index == newest or card.keep_visible]
    logged = [row for index, card in enumerate(cards) if not (index == newest or card.keep_visible) for row in card.log_rows]
    return shown, logged


ASK_HEADINGS = {list_records.AskKind.CHOICE: "Your answer",
                list_records.AskKind.GO: "Needs your go", list_records.AskKind.APPROVAL: "Needs your approval"}
ASK_BUTTONS = {list_records.AskKind.GO: "Go", list_records.AskKind.APPROVAL: "Approved"}
ASK_NOTES = {list_records.AskKind.CHOICE: "Your answer goes to {agent}.",
             list_records.AskKind.GO: "Pressing Go sends your go to {agent}.",
             list_records.AskKind.APPROVAL: "Pressing Approved sends your approval to {agent}."}
UNIT_ROLES = {"direct": ("a", "unit director"), "merge": ("the", "merge director"), "style": ("the", "style director")}
KIND_ROLES = {"unit": "unit director", "session": "standalone session"}


def staff_role_html(member: staff.StaffRow, names: staff_names.StaffNames) -> str:
    """Show the staff role and parent in the Go box."""
    if (member.kind == "producer"
            and (keeper := record_store.configured_list_producer(conf.read_or_repository("console"), names.members)) is not None
            and keeper.id == member.id):
        return "the " + names.role_label("producer", "List producer")
    article, role = (UNIT_ROLES[member.unit_type.value]
                     if isinstance(member.unit_type, staff.UnitDetails) and not is_test_kind(member.kind)
                     else ("a", KIND_ROLES.get(member.kind, member.kind)))
    parent = names.members.by_id(member.parent.id) if isinstance(member.parent, staff.ReportsTo) else None
    return article + " " + names.role_label(role, role) + (" of " + names.html(parent.id, parent.name) if parent is not None else "")


def go_sent_html(ask: list_records.Ask, names: staff_names.StaffNames) -> str:
    """Say where a given Go went until its target starts; the log then shows the start and the result."""
    agent = names.html(ask.target, owner_name(names.members, ask.target))
    return (f'<p class="list-go-sent" data-go-sent="{html.escape(ask.ask_id, quote=True)}" role="status">'
            + f'<b>Go sent to</b> {agent}. This log shows when {agent} starts and when it is done.</p>')


def given_go_html(item: list_records.ListItem, ask: list_records.Ask, names: staff_names.StaffNames) -> str:
    """Show where a Go went, or that its record is lost. A later Go takes the place of a lost one."""
    if not go_lost(review_link.review_root(), ask) or not isinstance(ask.closed, datetime):
        # A target who got the Go can leave the staff later, so the log must also name the failure.
        gone = (names.members.completeness is staff.StaffCompleteness.COMPLETE and names.members.by_id(ask.target) is None
                and any(isinstance(line.what, list_records.GoNotDelivered) and line.what.ask.go_id == ask.go_id
                        and line.what.recipient == ask.target for line in item.log))
        return "" if gone else go_sent_html(ask, names)
    closed = ask.closed
    replaced = any(later.kind is ask.kind and later.go_id and later.opened >= closed for later in item.asks)
    return "" if replaced else unapplied_saves.lost_go_html(closed)


def go_form_fields(entry: ListRecord, ask: list_records.Ask, secret: str,
                   update: list_records.UnreadUpdate | list_records.NoUnreadUpdate, change_read: str = "") -> str:
    """Give the hidden fields of a Go form: the signed ask and the unread replies that the page shows with it."""
    token = signed_token(secret, entry.keeper, entry.item.id, go_ledger.token_prefix(ask.ask_id))
    fields = {"keeper": entry.keeper, "id": entry.item.id, "ask": ask.ask_id, "token": token}
    if isinstance(update, list_records.UnreadUpdate):
        fields["seen_update"] = update.fingerprint
    if change_read:
        fields["change_read"] = change_read
    return ''.join(f'<input type="hidden" name="{name}" value="{html.escape(value, quote=True)}">'
                   for name, value in fields.items())


def approval_form(entry: ListRecord, ask: list_records.Ask, secret: str, *, note_id: str = "", note: str = "",
                  change_read: str = "",
                  update: list_records.UnreadUpdate | list_records.NoUnreadUpdate | None = None) -> str:
    """Sign the same ask in the wide row and the item card. The item of a wide row has no log, so the row gives `update`."""
    shown = the_list.unread_update(entry.item) if update is None else update
    hidden = go_form_fields(entry, ask, secret, shown, change_read)
    description = f' aria-describedby="{note_id}"' if note_id else ' class="primary"'
    help_text = f'<small id="{note_id}">{note}</small>' if note_id else ''
    if isinstance(ask.details, list_records.ChoiceDetails):
        buttons: list[str] = []
        for index, label in enumerate(ask.details.answers):
            primary = ' class="primary"' if index == 0 else ""
            name = html.escape(label)
            buttons.append(f'<button type="submit" name="answer" value="{name}"{primary}{description if note_id else ""}>{name}</button>')
        group = '<div class="stop-answers">' + ''.join(buttons) + '</div>'
        style = ' class="stop-controls"' if note_id else ""
        return f'<form method="post" action="{go_ledger.GO_PATH}" data-go-form{style}>' + hidden + group + help_text + '</form>'
    return (f'<form method="post" action="{go_ledger.GO_PATH}" data-go-form>' + hidden
            + f'<button type="submit"{description}>{ASK_BUTTONS[ask.kind]}</button>' + help_text + '</form>')


def agent_question_fields(question: list_records.AgentQuestion, link: Callable[[str], str]) -> str:
    subject = question.subject
    if isinstance(subject, list_records.FoundWork):
        return (f'<dt>Found work</dt><dd>{link(html.escape(subject.title))}</dd>'
                + f'<dt>Why</dt><dd>{link(item_text_html(subject.words))}</dd>'
                + f'<dt>Done when</dt><dd>{link(item_text_html(subject.done_when))}</dd>'
                + f'<dt>Recommended</dt><dd>{subject.recommended.label} · {link(item_text_html(subject.reason))}</dd>')
    return f'<dt>Question</dt><dd>{link(item_text_html(question.words))}</dd>'


def agent_question_box(entry: ListRecord, question: list_records.AgentQuestion, secret: str,
                       names: staff_names.StaffNames, links: AnswerLinks, change_read: str = "") -> str:
    subject = question.subject
    heading = html.escape(f"question-{entry.key.replace('/', '-')}-{question.question_id}")
    asker = names.html(question.asker, owner_name(names.members, question.asker))
    details = f'<dt>From</dt><dd>{asker}</dd>' + agent_question_fields(question, partial(linked_html, links=links))
    if isinstance(subject, list_records.FoundWork):
        buttons = "".join(
            f'<button name="action" value="answer-question" data-answer="{choice.value}"'
            + (' data-suggested' if choice is subject.recommended else '')
            + f'>{choice.label}</button>' for choice in list_records.FoundWorkAnswer)
    else:
        buttons = '<button name="action" value="answer-question" data-answer="words" data-needs-words disabled>Answer</button>'
    note = "The work waits for your answer." if isinstance(subject, list_records.WaitingWork) else "The work continues."
    signature: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT
    if not isinstance(entry.item.owner, list_records.UnassignedOwner):
        signature = the_list.ListQuestionRouting(names.members).question_back_receiver(entry.keeper, entry.item).signature
    buttons += '<button name="action" value="question" data-needs-words disabled>Ask question back</button>'
    return (f'<section class="list-ask" aria-labelledby="{heading}"><h3 id="{heading}">Question to you</h3>'
            + f'<dl>{details}</dl><p>{note}</p>'
            + f'<form method="post" data-agent-reply="{question.question_id}" aria-labelledby="{heading}">'
            + signed_form_fields(entry, secret, ask_signature=signature, change_read=change_read)
            + f'<input type="hidden" name="question_id" value="{question.question_id}">'
            + '<input type="hidden" name="until" value="">'
            + f'<textarea class="list-composer" id="words-{heading}" name="words" rows="3" placeholder="Your words" '
            + 'aria-label="Your words"></textarea>'
            + page_frame.SAVE_WAIT + buttons + '<span role="alert" hidden></span></form></section>')


def choice_recipients(item: list_records.ListItem, target: staff.StaffId) -> tuple[staff.StaffId, ...]:
    recipients = [target]
    if not isinstance(item.owner, list_records.UnassignedOwner):
        recipients.append(item.owner)
    recipients.append(item.producer)
    return tuple(dict.fromkeys(recipients))


def ask_fields(ask: list_records.Ask, recipient: str, link: Callable[[str], str]) -> str:
    return (f'<dl><dt>What</dt><dd>{link(item_text_html(ask.what))}</dd>'
            + f'<dt>Who needs it</dt><dd>{recipient}</dd>'
            + f'<dt>Why</dt><dd>{link(item_text_html(ask.why))}</dd></dl>')


def ask_boxes(entry: ListRecord, secret: str, names: staff_names.StaffNames, links: AnswerLinks,
              change_read: str = "") -> str:
    """Show open approvals, choices and the target of each Go.

    Open Go requests show in the Needs me list (go_rows), not in the row.
    """
    given = [ask for ask in entry.item.asks if ask.kind is list_records.AskKind.GO and ask.state is list_records.GoState.GIVEN]
    noted = unapplied_saves.lost_goes(entry.keeper, entry.item.id) if given else set[str]()
    boxes = [box for ask in given if ask.ask_id not in noted and (box := given_go_html(entry.item, ask, names))]
    row_id = entry.key.replace("/", "-")
    for ask in the_list.answerable_asks(entry.item, names.members):
        if ask.kind is list_records.AskKind.GO:
            continue
        member = names.members.by_id(ask.target)
        assert member is not None
        recipients = choice_recipients(entry.item, ask.target) if ask.kind is list_records.AskKind.CHOICE else (member.id,)
        agents = ", ".join(names.html(person, names.members.page_name(person)) for person in recipients)
        box_id = html.escape(f"ask-{row_id}-{ask.ask_id}", quote=True)
        boxes.append(
            f'<section class="list-ask" data-ask="{ask.ask_id}" aria-labelledby="{box_id}">'
            + f'<h3 id="{box_id}">{ASK_HEADINGS[ask.kind]}</h3>'
            + ask_fields(ask, f"{names.html(member.id, member.name)}, {staff_role_html(member, names)}",
                         partial(linked_html, links=links))
            + approval_form(entry, ask, secret, note_id=box_id+"-note",
                            note=ASK_NOTES[ask.kind].format(agent=agents), change_read=change_read)
            + '</section>')
    if entry.item.agent_questions and new_model(entry.keeper):
        boxes.extend(agent_question_box(entry, question, secret, names, links, change_read)
                     for question in list_questions.open_questions(entry.item))
    return '<div class="list-asks">' + ''.join(boxes) + '</div>' if boxes else ''


def go_request_row(entry: ListRecord, ask: list_records.Ask, requesters: Requesters) -> ForYouRow:
    """Show one open Go request as a shared For you row in the Needs me list."""
    href = PAGE_PATH + page_frame.list_item_fragment(entry.keeper, entry.item.number, only_item=True)
    return ForYouRow(f"list-go/{entry.key}/{ask.ask_id}", "action", ask.what, "", "", "",
                     owner_name(requesters.members, ask.target), ask.why, ask.stops, ask.opened.isoformat(),
                     "open", "automatic", requester_reference=ask.target, requesters=requesters, question_href=href)


def go_rows(root: Path, members: staff.StaffSnapshot | None = None, *,
            failures: record_store.RecordReadFailures | None = None) -> tuple[for_you_page.GoRow, ...]:
    """Read the open Go requests from the published List rows, each with the signed fields of its Go and No forms."""
    if members is None:
        members = staff.snapshot()
    items = the_list.studio_request_items(failures if failures is not None else record_store.RecordReadFailures())
    requesters = Requesters(members)
    secret = form_secret(root)
    rows: list[for_you_page.GoRow] = []
    for row in items:
        entry = ListRecord(row.keeper, row.item)
        for ask in the_list.go_requests(entry.item, members):
            fields = go_form_fields(entry, ask, secret, row.unread_update)
            rows.append(for_you_page.GoRow(go_request_row(entry, ask, requesters), fields))
    return tuple(rows)


def shown_state_time(item: list_records.ListItem, answers: Iterable[datetime]) -> list_records.Timestamp:
    if item.state is list_records.ItemState.CLOSED:
        if latest := max(answers, default=None):
            return latest
        waiting = (datetime.fromisoformat(q.asked_at) for q in the_list.active_questions(item) if q.answer is None)
        if asked := max(waiting, default=None):
            return asked
    return item.state_entered


def report_state_time(item: list_records.ListItem, today: datetime, *,
                      answers: Iterable[datetime] | Literal["record"] = "record") -> str:
    if not isinstance(item.report, list_records.ListReport):
        return ""
    if answers == "record":
        answers = list_records.unread_reply_times(item).values() if item.state is list_records.ItemState.CLOSED else ()
    if isinstance(moment := shown_state_time(item, answers), datetime):
        return 'Since ' + time_html(moment, today)
    return ""


NEXT_STEP_COMMAND_LABEL = "Run this command:"
NEXT_STEP_COMMAND = re.compile(
    r"`[^`\n]+`|(?<![\w`])(?P<label>(?i:run) this command:)(?:[ \t]*`(?P<command>[^`\n]+)`(?!`)(?:\.(?![\w.]))?)?"
)
NEXT_STEP_FENCE = re.compile(
    r"(?m)^[ \t]*(?P<marker>(?P<char>`|~)(?P=char){2,})[^\n]*\n"
    + r"(?:(?P<body>[\s\S]*?)^[ \t]*(?P=marker)(?P=char)*[ \t]*(?=\n|$)|[\s\S]*\Z)"
)


def next_step_in_panel(item: list_records.ListItem) -> bool:
    return item.state is list_records.ItemState.CLOSED or awaits_check(item)


def _next_step_command(before: str, command: str, after: str = "") -> str:
    box = '<div class="list-command">' + page_frame.copy_code_block(command) + '</div>'
    return item_text_html(before, paragraphs=True) + box + item_text_html(after, paragraphs=True)


class ListProgress(NamedTuple):
    latest_status: str
    status_time: list_records.Timestamp
    next_step: str
    repair_producer_html: str

    def next_step_cell(self, item: list_records.ListItem, links: Callable[[], AnswerLinks], *,
                       location: item_links.ItemLinkLocation = item_links.ItemLinkLocation.STUDIO_DIALOG) -> str:
        """Read the links only for a next step that names an item or a tag."""
        if next_step_in_panel(item):
            return "—"
        markup = self.next_step_html()
        named = any(chain(item_links.reference_numbers(markup), item_links.reference_tags(markup)))
        return linked_html(markup, links(), location=location) if named else markup

    def next_step_html(self) -> str:
        if self.repair_producer_html:
            return '<p>' + self.repair_producer_html + ' repairs it again</p>'
        original = self.next_step or "Not recorded"
        label = NEXT_STEP_COMMAND_LABEL
        if " this command:" not in original:
            return item_text_html(original, paragraphs=True)
        text = original.replace("\r\n", "\n").replace("\r", "\n")
        fences = list(NEXT_STEP_FENCE.finditer(text))

        def in_fence(position: int) -> bool:
            return any(fence.start() <= position < fence.end() for fence in fences)

        labels = [match for match in NEXT_STEP_COMMAND.finditer(text) if match["label"]]
        if len(labels) == 1 and not in_fence(labels[0].start()):
            match = labels[0]
            if match["command"] and match["command"].strip():
                return _next_step_command(text[:match.end("label")], match["command"], text[match.end():])
        if label not in text:
            return item_text_html(original, paragraphs=True)
        paragraphs: list[str] = []
        start = 0
        for blank in change_browser.BLANK_LINE.finditer(text):
            if in_fence(blank.start()):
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
                return _next_step_command(text[:start], command)
        return item_text_html(original, paragraphs=True)


def item_progress(item: list_records.ListItem, names: staff_names.StaffNames, schedule: DisplayedSchedule) -> ListProgress:
    latest_status, status_time = item.latest_status, item.latest_status_time
    _, next_step = displayed_work(item, schedule)
    repair_producer_html = ""
    if isinstance(list_records.ask_report(item), list_records.ListReport):
        use_repair_status = True
        use_repair_step = item.state is list_records.ItemState.WORKING and not next_step
        for entry in reversed(item.log):
            event = entry.what
            if isinstance(event, list_records.PageFeedback) and event.action is list_records.ReportVerdict.NOT_FIXED:
                if use_repair_status:
                    latest_status = "Not fixed: " + event.words if event.words else "Not fixed"
                    status_time = entry.time
                if use_repair_step:
                    producer = owner_name(names.members, item.producer)
                    next_step = producer + " repairs it again"
                    repair_producer_html = names.html(item.producer, producer)
                break
            if isinstance(event, list_records.FieldChange):
                use_repair_status = use_repair_status and "latest_status" not in event.fields
                use_repair_step = use_repair_step and "state" not in event.fields and "next_step" not in event.fields
            if not (use_repair_status or use_repair_step):
                break
    return ListProgress(latest_status, status_time, next_step, repair_producer_html)


class ItemLinkSource(NamedTuple):
    time: datetime
    field: str
    text: str


def field_link_text(fields: Mapping[str, object]) -> Iterable[tuple[str, str]]:
    for field, value in fields.items():
        if field not in FIELD_LABELS:
            continue
        if isinstance(value, str):
            if has_item_link_text(value):
                yield FIELD_LABELS[field], value
        elif isinstance(value, (list_records.CheckCondition, list_records.EtaDescription)):
            if has_item_link_text(value.text):
                yield FIELD_LABELS[field], value.text
        elif isinstance(value, list_records.ScheduledRun):
            yield FIELD_LABELS["next_step"], value.words
        elif isinstance(value, list_records.ScheduledSeries):
            yield FIELD_LABELS["next_step"], value.first.words
            for exception in value.exceptions:
                if isinstance(exception.run, list_records.ScheduledRun):
                    yield FIELD_LABELS["next_step"], exception.run.words
        elif field == "blocked_by":
            for dependency in cast(tuple[list_records.ItemDependency, ...], value):
                if has_item_link_text(dependency.condition):
                    yield FIELD_LABELS[field], dependency.condition


def log_link_text(content: list_records.LogContent) -> Iterable[tuple[str, str]]:
    if isinstance(content, list_records.FieldChange):
        yield from field_link_text(content.fields)
    elif (isinstance(content, list_records.PageFeedback) and content.can_deliver() and not content.assignment_notice
          and not (content.action == "follower-start" and content.state == "sent")):
        yield "Feedback", content.words
    elif isinstance(content, list_records.QuestionClosed):
        yield "Question", content.question.words
    elif isinstance(content, list_records.ReturnedAnswer):
        yield "Answer", content.words
    elif isinstance(content, (list_records.AskOpened, list_records.GoGiven, list_records.GoNotDelivered)):
        yield "What", content.ask.what
        yield "Why", content.ask.why
    elif isinstance(content, str):
        yield "Note", content


def item_link_sources(item: list_records.ListItem, log_candidates: Iterable[list_records.ItemChange],
                      displayed_next_step: str) -> Iterable[ItemLinkSource]:
    for change in log_candidates:
        content = change.what
        for field, text in log_link_text(content):
            if has_item_link_text(text):
                source_time = (datetime.fromisoformat(content.question.asked_at).astimezone(UTC)
                               if isinstance(content, list_records.QuestionClosed) else change.time)
                yield ItemLinkSource(source_time, field, text)
    for question in item.questions:
        if has_item_link_text(question.words):
            asked = datetime.fromisoformat(question.asked_at).astimezone(UTC)
            yield ItemLinkSource(asked, "Question", question.words)
        if question.answer is not None and has_item_link_text(question.answer.text):
            answered = datetime.fromisoformat(question.answer.answered_at).astimezone(UTC)
            yield ItemLinkSource(answered, "Answer", question.answer.text)
    for ask in item.asks:
        if has_item_link_text(ask.what):
            yield ItemLinkSource(ask.opened, "What", ask.what)
        if has_item_link_text(ask.why):
            yield ItemLinkSource(ask.opened, "Why", ask.why)
    fields = {"title": item.title, "blocked_by": item.blocked_by, "next_check": item.next_check, "eta": item.eta,
              "next_step": item.next_step, "latest_status": item.latest_status, "evidence": item.evidence,
              "done_when": item.done_when, "closing_words": item.closing_words}
    updated = item.updated if isinstance(item.updated, datetime) else datetime.max.replace(tzinfo=UTC)
    for field, text in field_link_text(fields):
        yield ItemLinkSource(updated, field, text)
    if displayed_next_step != item.next_step and has_item_link_text(displayed_next_step):
        yield ItemLinkSource(updated, FIELD_LABELS["next_step"], displayed_next_step)


def console_item_label(address: SplitResult) -> str:
    path = address.path.removesuffix(".html")
    if path.endswith(("/console/review", STUDIO_CARD_PATH)):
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
        place = query.get(console_paths.CONSOLE_PLACE_PREFIX + page, [""])[0]
        try:
            destination = urlsplit(place)
        except ValueError:
            destination = address
        if page == "review" and not place:
            return "Review item"
    return console_item_label(destination) or address.netloc.rsplit("@", 1)[-1] + address.path


@dataclass(frozen=True)
class PictureLinkStore:
    root: Path
    links: picture_links.ConsolePictureLinks = field(default_factory=picture_links.ConsolePictureLinks)

    @cached_property
    def _by_item(self) -> dict[str, list[image_store.ImageReference]]:
        return image_store.linked_pictures(images.images_root(self.root))

    def linked_to(self, keeper: staff.StaffId, identity: str) -> Iterable[image_store.ImageRecord]:
        """Read the kept pictures whose records name this item, oldest first."""
        links = self._by_item.get(identity)
        if links is None:
            return
        folder = list_records.list_folder_identity(keeper)
        for link in links:
            try:
                if (image_store.is_removed(images.images_root(self.root) / link["id"])
                        or list_records.list_folder_identity(images.linked_image_keeper(link, identity)) != folder):
                    continue
                record = images.list_link_picture(self.root, link["id"])
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                continue
            if not isinstance(record, image_store.PictureUnavailable):
                yield record


@dataclass(frozen=True)
class PictureLinkAccess:
    store: PictureLinkStore
    form_secret: str


class ListPictureLinks(Enum):
    ADDRESSES_ONLY = "the panel has no picture store or signed actions"


class PlainItemLink(Enum):
    ADDRESS = "show the address without a picture"
    PICTURE_UNAVAILABLE = "show the address while the replacement is unavailable"


@dataclass(frozen=True)
class ItemLinkRow:
    match: item_links.ItemUrlMatch
    field: str
    picture: image_store.ImageRecord | PlainItemLink


def item_link_rows(entry: ListRecord, log: ItemLog, displayed_next_step: str,
                   pictures: PictureLinkStore | ListPictureLinks) -> Iterable[ItemLinkRow]:
    """Select the addresses in source order, then the linked pictures that have no address in the item."""
    item = entry.item
    seen_urls: set[str] = set()
    seen_pictures: set[str] = set()
    for source in sorted(item_link_sources(item, log.url_candidates, displayed_next_step), key=lambda source: source.time):
        for match in item_url_matches(source.text):
            if match.text in seen_urls:
                continue
            seen_urls.add(match.text)
            if (isinstance(pictures, PictureLinkStore)
                    and isinstance(identity := pictures.links.picture_id(match.text, match.address), str)):
                try:
                    record = images.list_link_picture(pictures.root, identity)
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    pass
                else:
                    if record is image_store.PictureUnavailable.REPLACEMENT_UNAVAILABLE:
                        yield ItemLinkRow(match, source.field, PlainItemLink.PICTURE_UNAVAILABLE)
                        continue
                    if record is image_store.PictureUnavailable.DELETED or record["id"] in seen_pictures:
                        continue
                    seen_pictures.add(record["id"])
                    yield ItemLinkRow(match, source.field, record)
                    continue
            yield ItemLinkRow(match, source.field, PlainItemLink.ADDRESS)
    if isinstance(pictures, PictureLinkStore):
        for record in pictures.linked_to(entry.keeper, item.id):
            if record["id"] not in seen_pictures:
                seen_pictures.add(record["id"])
                url = picture_links.console_link("", record["id"])
                yield ItemLinkRow(item_links.ItemUrlMatch(0, url, urlsplit(url)), "", record)


def picture_thumbnails(record: image_store.ImageRecord) -> str:
    if Path(record["file"]).suffix.casefold() in image_store.VIDEO_SUFFIXES:
        return ""
    files = images.shown_files(record)
    thumbnails = ''.join(change_page.change_thumbnail(images.image_path(record, file),
                         f'{label} · {record["title"]}' if label else record["title"]) for label, file in files)
    group = ' data-image-zoom-group' if len(files) > 1 else ''
    return f'<div class="item-picture-thumbnails"{group}>{thumbnails}</div>'


def item_links_html(entry: ListRecord, log: ItemLog, displayed_next_step: str,
                    pictures: PictureLinkAccess | ListPictureLinks, investigation_keys: frozenset[str],
                    definition: workflow.Definition) -> str:
    item = entry.item
    blockers = [
        f'<li><a data-record-jump href="{html.escape(item_link(entry.keeper, link.number))}">#{link.number}</a>'
        + ' — ' + item_text_html(link.condition) + '</li>' for link in item.blocked_by
        if link.condition != the_list.AFTER_CONDITION  # The Sequence shows After links.
    ]
    links: list[str] = []
    has_pictures = False
    store = pictures.store if isinstance(pictures, PictureLinkAccess) else pictures
    for link in item_link_rows(entry, log, displayed_next_step, store):
        match, field, record = link.match, link.field, link.picture
        if field == FIELD_LABELS["unit"]:
            field = log.unit_label
        if field == FIELD_LABELS["needs_me_sentence"]:
            field = html.escape(definition.word(list_records.ItemMark.NEEDS_ME))
        target = studio_link(match)
        if target.review_key in investigation_keys:
            continue
        url = match.text
        row, delete, thumbnails = '<li>', '', ''
        if not isinstance(record, PlainItemLink):
            has_pictures = True
            row = f'<li data-list-picture="{record["id"]}">'
            delete = ('<span class="picture-delete-slot"><button type="button" data-delete-picture'
                      + ' aria-label="Delete picture" aria-description="Delete picture">'
                      + page_frame.icon_svg("trash") + '</button></span>')
            thumbnails = picture_thumbnails(record)
        links.append(row + item_url_html(target.href, item_url_label(match.address), "item-link-label")
                     + f'<span class="item-link-field">{field}</span>{delete}'
                     + f'<span class="item-link-address">{html.escape(url)}</span>{thumbnails}</li>')
    if not blockers and not links:
        return ""
    signed = failure = ''
    if has_pictures and isinstance(pictures, PictureLinkAccess):
        request, token = signed_item_request(entry, pictures.form_secret)
        signed = f' data-request="{html.escape(request, quote=True)}" data-token="{token}"'
        failure = page_frame.action_failure(None)
    rows = ''.join(blockers) + ''.join(links)
    revision = hashlib.sha256(rows.encode()).hexdigest()[:24]
    return ('<section class="item-links"><h3>Links</h3>' + f'<ul data-links-revision="{revision}"{signed}>' + rows
            + '</ul>' + failure + '</section>')


def linked_numbers(item: list_records.ListItem) -> tuple[int, ...]:
    """Give the items that one item links to, Related or After."""
    return tuple(sorted({*item.related_to, *the_list.after_numbers(item)}))


# Keep the indexes from the latest published page. Each request adds its own holds and layout.
_published_links: dict[Path, tuple[the_list.ListLinkVersion, the_list.ListProjectionLinks]] = {}
_link_lock = threading.Lock()
_folder_loads: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)


@dataclass(frozen=True)
class ListLinks:
    """The links and new-item sources of one folder, and a reader for its items."""

    keeper: staff.StaffId
    sequence: the_list.SequenceLinkIndex
    read: Callable[[int], list_records.ListItem | list_records.ListSummary | None]
    sources: Mapping[int, the_list.NewItemSource]
    held_unlinks: tuple[HeldSequenceUnlink, ...] = ()
    tags: frozenset[str] = frozenset()
    plan_done: Callable[[list_records.ListItem | list_records.ListSummary], bool] = lambda plan: False
    closed_imports: Collection[int] = ()
    plans: plan_state.PlanIndex = field(default_factory=plan_state.PlanIndex)
    _sequences: dict[tuple[list_settings.Model, int | tuple[the_list.SequenceLink, ...]], SequenceGroup] = field(
        default_factory=dict, init=False)

    @cached_property
    def _held_by_edge(self) -> dict[the_list.SequenceLink, list[HeldSequenceUnlink]]:
        holds: dict[the_list.SequenceLink, list[HeldSequenceUnlink]] = {}
        for unlink in self.held_unlinks:
            for edge in unlink.target.removed_links:
                holds.setdefault(edge, []).append(unlink)
        return holds

    @cached_property
    def _sequence_with_holds(self) -> the_list.SequenceLinkIndex:
        # Keep the removed links in the view until the server finishes the write.
        return self.sequence.with_links(self._held_by_edge) if self.held_unlinks else self.sequence

    def plan_count(self, item: list_records.ListItem | list_records.ListSummary) -> str:
        """Give the closed count of the Plan that has this item."""
        return self.plans.closed_counts.get(item.part_of, "") if isinstance(item.part_of, int) else ""

    def sequence_version(self, item: list_records.ListItem | list_records.ListSummary, today: datetime, *,
                         model: list_settings.Model) -> str:
        """Change the card when its Sequence or the count of its Plan changes."""
        return self.group(item, today, model=model).version if self.has_sequence(item.number) else self.plan_count(item)

    def group(self, item: list_records.ListItem | list_records.ListSummary, today: datetime, *,
              model: list_settings.Model) -> SequenceGroup:
        index = self._sequence_with_holds
        edges = index.group(item.number)
        key = (model, edges if edges and all(edge.order is the_list.LinkOrder.AFTER for edge in edges) else item.number)
        cached = self._sequences.get(key)
        if cached is not None and cached.today == today:
            return cached
        held = tuple(dict.fromkeys(unlink for edge in edges for unlink in self._held_by_edge.get(edge, [])))
        steps = index.steps(item.number)
        items = {number: found for step in steps for number in step
                 if (found := item if number == item.number else self.read(number)) is not None}
        if model is list_settings.Model.NEW:
            for number, found in items.items():
                if list_records.item_type(found) is list_records.ItemType.PLAN:
                    summary = found if isinstance(found, list_records.ListSummary) else the_list.list_summary(self.keeper, found)
                    items[number] = replace(summary, state=self.plans.state(found, self.read))
        checks = {number: check_row_html(found, today, parked=the_list.parking_active(found.parked_until, today))
                  for number, found in items.items() if state_pill_hidden(found)}
        holds = tuple(sequence_view.Hold(unlink.hold, unlink.target.number, unlink.undo_until) for unlink in held)
        group = SequenceGroup(steps, items, {number: waiting_befores(found, self, model) for number, found in items.items()},
                              edges, holds, today, checks,
                              {found.part_of: self.plan_count(found) for found in items.values() if isinstance(found.part_of, int)})
        self._sequences[key] = group
        return group

    def has_sequence(self, number: int) -> bool:
        return bool(self._sequence_with_holds.group(number))

    @staticmethod
    def of_records(entries: Iterable[ListRecord],
                   held_unlinks: Mapping[Path, tuple[HeldSequenceUnlink, ...]] | None = None) -> dict[Path, ListLinks]:
        """Index the shown rows by folder; a full page has every row in memory."""
        keepers: dict[Path, staff.StaffId] = {}
        folders: dict[Path, dict[int, list_records.ListItem]] = {}
        sources: dict[Path, dict[int, the_list.NewItemSource]] = {}
        for entry in sorted(entries, key=lambda entry: entry.item.number, reverse=True):
            folder = list_records.list_folder_identity(entry.keeper)
            keepers[folder] = entry.keeper
            folders.setdefault(folder, {})[entry.item.number] = entry.item
            sources.setdefault(folder, {}).update(the_list.new_item_sources(entry.keeper, entry.item))
        links: dict[Path, ListLinks] = {}
        for folder, items in folders.items():
            sequence = the_list.SequenceLinkIndex(
                link for item in items.values() for link in the_list.SequenceLink.of(item))
            index = the_list.ListProjectionLinks(items, sequence, sources[folder],
                frozenset(tag.text for item in items.values() for tag in item.tags), plan_state.PlanIndex(items.values()))
            held = () if held_unlinks is None else held_unlinks.get(record_store.live_list_folder(folder), ())
            links[folder] = ListLinks.projected(keepers[folder], index, held)
        return links

    @staticmethod
    def projected(keeper: staff.StaffId, index: the_list.ListProjectionLinks,
                  held_unlinks: tuple[HeldSequenceUnlink, ...],
                  closed_imports: Collection[int] = ()) -> ListLinks:
        # Only the new model counts the Plans.
        return ListLinks(keeper, index.sequence, index.references.get, index.sources, held_unlinks, index.tags,
                         lambda plan: plan.number in index.done_plans, closed_imports, index.plans)

    @staticmethod
    def loaded(keeper: staff.StaffId, *, held_unlinks: tuple[HeldSequenceUnlink, ...] = ()) -> ListLinks:
        """Read the links and reference fields for a single item."""
        folder = list_records.list_folder_identity(keeper)

        def published() -> the_list.ListProjectionLinks | None:
            with _link_lock:
                saved = _published_links.get(folder)
            return saved[1] if saved is not None and saved[0] == the_list.list_link_version(folder) else None

        index = published()
        if index is None:
            with _link_lock:
                load = _folder_loads[folder]
            with load:
                index = published()
                if index is None:
                    index, version = the_list.folder_projection_links(keeper)
                    if version is not None:
                        with _link_lock:
                            _published_links[folder] = version, index

        @cache
        def read(number: int) -> list_records.ListItem | list_records.ListSummary | None:
            return index.references.get(number)

        def plan_done(plan: list_records.ListItem | list_records.ListSummary) -> bool:
            return index.plans.state(plan, read) in (list_records.ItemState.DELIVERED, list_records.ItemState.CLOSED)

        return ListLinks(keeper, index.sequence, read, index.sources, held_unlinks, index.tags, plan_done, plans=index.plans)

    @staticmethod
    def empty(keeper: staff.StaffId) -> ListLinks:
        return ListLinks(keeper, the_list.SequenceLinkIndex(()), lambda _: None, {})


def waiting_befores(item: list_records.ListItem | list_records.ListSummary, links: ListLinks,
                    model: list_settings.Model) -> tuple[int, ...]:
    """Give the open items before this item."""
    if item.state is list_records.ItemState.CLOSED:
        return ()

    def done(number: int) -> bool:
        if number in links.closed_imports:
            return True
        before = links.read(number)
        if before is None:
            return False
        if model is list_settings.Model.NEW and list_records.item_type(before) is list_records.ItemType.PLAN:
            return links.plan_done(before)
        return the_list.before_done(before)

    return tuple(number for number in the_list.after_numbers(item) if not done(number))


def shows_after(item: list_records.ListItem | list_records.ListSummary) -> bool:
    return (not the_list.before_done(item)
            and (item.state in (list_records.ItemState.NEW, list_records.ItemState.QUEUED)
                 or list_records.ItemMark.BLOCKED in item.marks))


def waits_line_html(numbers: Sequence[int], delay_hours: int = 0, *, model: list_settings.Model) -> str:
    """Name the open items and the delay after them."""
    if not numbers:
        return ''
    if delay_hours:
        complete = "is complete" if len(numbers) == 1 else "are complete"
        return (f'<small data-list-waits>Starts {delay_words(delay_hours)} after {item_names(numbers)}'
                + f' {complete}</small>')
    prefix = "After" if model is list_settings.Model.NEW else "Waits for"
    return f'<small data-list-waits>{prefix} {item_names(numbers)}</small>'


def waits_html(item: list_records.ListItem, links: ListLinks, model: list_settings.Model,
               queued: owner_work.QueuedWork | owner_work.NoWork) -> str:
    if isinstance(queued, owner_work.QueuedWork):
        delayed = waiting_befores(item, links, model) if item.start_delay_hours else ()
        text = queued.text(delay_items=delayed)
        ready = ' data-ready' if isinstance(queued.result, Ready) else ''
        note = f'<small data-list-readiness{ready}>{html.escape(text)}</small>' if text else ''
        return note + waits_line_html(delayed, item.start_delay_hours, model=model)
    show = shows_after(item) if model is list_settings.Model.NEW else list_records.ItemMark.BLOCKED in item.marks
    return waits_line_html(waiting_befores(item, links, model), item.start_delay_hours, model=model) if show else ''


def delay_note_html(item: list_records.ListItem) -> str:
    """Name where the start time of an item comes from when the After clock set it (List 1126)."""
    if the_list.follow_scheduled(item) is None or not item.start_delay_hours:
        return ''
    return (f'<small data-start-delay-note>{delay_words(item.start_delay_hours)} after'
            + f' {item_names(the_list.after_numbers(item))}</small>')


def sequence_unlink_target(body: str) -> SequenceUnlinkTarget | None:
    """Read the member that a request removes from its Sequence."""
    if parse_qs(body).get("action") != ["sequence-unlink"]:
        return None
    fields = list_action_fields(body)
    keeper, identity, _, _ = _list_request(fields)
    number, links = the_list.shown_sequence_unlink(identity, fields["words"][0])
    folder = record_store.live_list_folder(list_records.list_folder_identity(keeper))
    return SequenceUnlinkTarget(folder, keeper, int(identity.removeprefix("L")), number, links)


def sequence_eta(eta: list_records.Eta, today: datetime) -> str:
    if isinstance(eta, datetime) and eta.astimezone(today.tzinfo).date() == today.date():
        return "today " + list_time(eta, today)
    if isinstance(eta, list_records.EtaRange):
        return sequence_eta(eta.earliest, today) + " – " + sequence_eta(eta.latest, today)
    return eta_cell_text(eta, today)


def sequence_html(entry: ListRecord, sequence: SequenceGroup, members: staff.StaffSnapshot,
                  secret: str, *, model: list_settings.Model | Literal["read"] = "read",
                  definition: workflow.Definition) -> str:
    """Show the linked group and its controls from this item."""
    group_model = model if isinstance(model, list_settings.Model) else list_settings.read_model(list_records.folder(entry.keeper))

    def resolve(number: int) -> sequence_view.Card | sequence_view.MissingCard:
        found = sequence.items.get(number)
        if found is None:
            return sequence_view.MissingCard(number, item_link(entry.keeper, number))
        here = number == entry.item.number
        identity = f"linked-type-{entry.key.replace('/', '-')}-{number}"
        icon = type_icon(list_records.item_type(found), model=group_model, linked_icon_id=identity,
                         draw_icon=page_frame.icon_svg, definition=definition)
        eta = ''
        if not the_list.before_done(found):
            eta = ('No ETA yet' if isinstance(found.eta, list_records.EtaStatus)
                   else 'ETA ' + sequence_eta(found.eta, sequence.today))
        label = owner_name(members, found.owner)
        record = entry.item if here else found
        if label == staff.NAME_UNAVAILABLE and isinstance(record, list_records.ListItem) and the_list.closed_import(record):
            label = imported_owner_name(members, record.reviews)
        waiting = sequence.waits[number]
        if group_model is list_settings.Model.NEW and not shows_after(found):
            waiting = ()
        if here:
            delay = start_delay_html(found, waiting)
        else:
            show_wait = group_model is list_settings.Model.NEW or found.start_delay_hours or state_pill_hidden(found)
            waits = waits_line_html(waiting, found.start_delay_hours, model=group_model) if show_wait else ''
            if not waits and found.start_delay_hours and not the_list.before_done(found):
                waits = html.escape(start_delay_choice(found.start_delay_hours))
            delay = f'<div class="sequence-start">{CLOCK_ICON}{waits}</div>' if waits else ''
        return sequence_view.Card(number, item_links.item_target(entry.keeper, found).fragment(), found.title,
                                  label, icon, found.state, item_state_badges(found, location=ItemBadgeLocation.SEQUENCE, definition=definition),
                                  eta, delay, sequence.checks.get(number, ''))

    cards = {number: resolve(number) for step in sequence.steps for number in step}
    request, token = signed_item_request(entry, secret)
    return sequence_view.sequence_html(sequence, cards, entry.item.number, entry.item.part_of, request, token, definition)


NOT_ON_MAIN = '<span class="link-main not-yet">not yet</span>'
ON_MAIN = '<span class="link-main">on main</span>'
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


def start_delay_html(item: list_records.ListItem | list_records.ListSummary, waiting: Sequence[int]) -> str:
    """Set this item's start delay and name the items that it still waits for."""
    if item.state is list_records.ItemState.CLOSED or not the_list.after_numbers(item):
        return ''
    hours = item.start_delay_hours
    preset = hours in dict(START_DELAYS)
    options = ''.join(f'<option value="{value}"{' selected="selected"' if value == hours else ""}>{label}</option>'
                      for value, label in START_DELAYS)
    options += f'<option value="custom"{"" if preset else ' selected="selected"'}>Custom</option>'
    size = delay_unit(hours) if hours else 24
    units = ''.join(f'<option value="{value}"{' selected="selected"' if value == size else ""}>{label}</option>'
                    for value, label in DELAY_UNITS)
    after = f'<span>after {item_names(waiting)}</span>' if waiting else ''
    return (f'<div class="sequence-start" data-start-delay="{hours}">' + CLOCK_ICON + '<span>Starts</span>'
            + '<select class="link-order" data-start-delay-choice="" aria-label="Wait before this item starts">'
            + options + '</select>'
            + f'<span class="start-delay-custom" data-start-delay-custom=""{' hidden="hidden"' if preset else ""}>'
            + f'<input type="number" min="1" step="1" inputmode="numeric" value="{hours // size if hours else ""}"'
            + ' data-start-delay-count="" aria-label="Number of the wait"/>'
            + '<select class="link-order" data-start-delay-unit="" aria-label="Unit of the wait">' + units + '</select>'
            + '<span>later</span></span>' + after + '</div>')
NO_ETA = '<span class="link-eta">—</span>'


@dataclass(frozen=True)
class ItemChangesSection:
    """All linked changes of the item. A withdrawn change has no row, but its unread answer shows until nate reads it."""
    linked: tuple[tuple[review_items.ReviewItem, change_page.LinkedChange], ...] = ()

    @property
    def items(self) -> tuple[tuple[review_items.ReviewItem, change_page.LinkedChange], ...]:
        """Give the changes that have a row in the section."""
        return tuple((change, target) for change, target in self.linked if not review_page.withdrawn_change(change))

    @property
    def keys(self) -> frozenset[str]:
        """Include the withdrawn changes, so that no other part of the item shows one as a plain review link."""
        return frozenset(change.key for change, _ in self.linked)


@dataclass(frozen=True)
class LinkedChangeReply:
    change: review_items.ReviewItem
    answer: review_events.ReviewLog


@dataclass(frozen=True)
class UnreadItemReplies:
    list_times: Mapping[list_records.UnreadAnswerId, datetime] = field(
        default_factory=dict[list_records.UnreadAnswerId, datetime])
    linked: tuple[LinkedChangeReply, ...] = ()
    # The List copies of the linked replies. A verdict reads the linked reply, and then the List shows its copy.
    copies: Mapping[list_records.UnreadAnswerId, datetime] = field(
        default_factory=dict[list_records.UnreadAnswerId, datetime])

    def __bool__(self) -> bool:
        return bool(self.list_times or self.linked)

    @property
    def list_ids(self) -> frozenset[list_records.UnreadAnswerId]:
        return frozenset(self.list_times)

    @property
    def change_time(self) -> datetime | None:
        return max((reply.answer.time for reply in self.linked), default=None)

    def answer_times(self) -> Iterator[datetime]:
        yield from self.list_times.values()
        if (change_time := self.change_time) is not None:
            yield change_time

    def read_data(self) -> str:
        times = list(self.answer_times())
        if not times:
            return ''
        cutoff = max(times).astimezone(UTC)
        fingerprints = self.fingerprints_through(cutoff) | list_reply_fingerprints(self.copies, cutoff)
        return ','.join((cutoff.isoformat(), *sorted(fingerprints)))

    def fingerprints_through(self, cutoff: datetime) -> frozenset[str]:
        """Name each reply through the cutoff one time. A List copy is not a different reply."""
        return list_reply_fingerprints(self.list_times, cutoff) | {
            reply_fingerprint('change', (reply.change.key, reply.answer.who, reply.answer.words,
                                         reply.answer.feedback_request_id), reply.answer.time)
            for reply in self.linked if reply.answer.time <= cutoff
        }


def list_reply_fingerprints(times: Mapping[list_records.UnreadAnswerId, datetime], cutoff: datetime) -> frozenset[str]:
    return frozenset(
        reply_fingerprint('question', (identity,), time)
        if isinstance(identity, str)
        else reply_fingerprint('filed', (identity.source_key, identity.exchange_id), time)
        for identity, time in times.items() if time <= cutoff
    )


def reply_fingerprint(kind: str, identity: tuple[str, ...], time: datetime) -> str:
    return hashlib.sha256(json.dumps((kind, identity, time.astimezone(UTC).isoformat())).encode()).hexdigest()


def unread_item_replies(item: list_records.ListItem, changes: ItemChangesSection) -> UnreadItemReplies:
    """Find the replies that the List shows and can mark read."""
    with change_store.named(change.key for change, _ in changes.linked):
        linked = tuple(LinkedChangeReply(change, answer) for change, _ in changes.linked
                       for answer in review_page.unread_linked_change_answers(change))
    times = list_records.unread_reply_times(item)
    if not linked or not times:
        return UnreadItemReplies(times, linked)
    visible = {(reply.change.key, reply.answer.time, reply.answer.words.removeprefix('Answer: ')) for reply in linked}
    copies: dict[list_records.UnreadAnswerId, datetime] = {}
    # Keep a List copy if the linked Change no longer shows the reply.
    for entry in item.log:
        if (isinstance(answer := entry.what, list_records.ReturnedAnswer)
                and (answer.identity.source_key, entry.time, answer.words) in visible
                and (time := times.pop(answer.identity, None)) is not None):
            copies[answer.identity] = time
    return UnreadItemReplies(times, linked, copies)


def shown_replies_digest(observed: str) -> str:
    return hashlib.sha256(observed.encode()).hexdigest() if observed else ''


@dataclass(frozen=True)
class ShownReplyRead:
    cutoff: list_records.Timestamp
    fingerprints: frozenset[str] = frozenset()


def shown_reply_read(prefix: ListFormRequestPrefix, observed: str) -> ShownReplyRead:
    if not secrets.compare_digest(prefix.shown_replies, shown_replies_digest(observed)):
        raise question_record.AnswerRefused('Use Mark read on the List item.')
    return parse_reply_read(observed)


def parse_reply_read(observed: str) -> ShownReplyRead:
    if not observed:
        return ShownReplyRead(list_records.NoTimestamp.UNSET)
    cutoff, *fingerprints = observed.split(',')
    try:
        return ShownReplyRead(datetime.fromisoformat(cutoff), frozenset(fingerprints))
    except ValueError as error:
        raise question_record.AnswerRefused('Open the item again to mark its replies read.') from error


class LinkedAnswerChanged(the_list.ActionChanged):
    """A reply arrived after the List detail opened."""


def prepare_item_reply_read(root: Path, keeper: staff.StaffId, shown_read: ShownReplyRead,
                            item: list_records.ListItem, *, moves_question: bool = False) -> the_list.PreparedReplyRead:
    """Prepare the read from the same replies that the detail shows.

    Mark read moves a question to its next state, so it needs all replies on the page.
    """
    changes = item_changes(ListRecord(keeper, item),
                           review_page.read_linked_changes(root, set(item.reviews), staff.snapshot(), zone=user_zone()))
    replies = unread_item_replies(item, changes)
    cutoff = shown_read.cutoff
    if isinstance(cutoff, datetime) and replies.fingerprints_through(cutoff) - shown_read.fingerprints:
        raise LinkedAnswerChanged(the_list.NEW_ANSWER_REFUSAL)

    def within_cutoff(time: datetime) -> bool:
        return isinstance(cutoff, datetime) and time <= cutoff

    later_change = any(not within_cutoff(reply.answer.time) for reply in replies.linked)
    if moves_question and the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY and later_change:
        raise LinkedAnswerChanged(the_list.NEW_ANSWER_REFUSAL)
    writes: dict[str, tuple[review_items.ChangeSource, Path, datetime]] = {}
    for reply in replies.linked:
        stamp = reply.answer.time
        if not within_cutoff(stamp):
            continue
        source = reply.change.source
        assert isinstance(source, review_items.ChangeSource)
        production = source.assignment.production
        if not isinstance(production, Path):
            raise question_record.AnswerRefused('The change has no production document.')
        previous = writes.get(reply.change.key)
        if previous is None or stamp > previous[2]:
            writes[reply.change.key] = (source, production, stamp)

    # A moved change is in the item, whose write lock the caller holds.
    moved = change_store.moved()

    def save() -> None:
        if not moved:
            for source, production, stamp in writes.values():
                change_review.record_review_log(source.path, source.row['#'], 'Marked read', production, event_time=stamp)

    def with_receipts(edited: list_records.ListItem) -> list_records.ListItem:
        if moved:
            for key, (_, _, stamp) in writes.items():
                edited = change_store.with_event(edited, key, review_events.ReviewLog(stamp, 'nate', 'Marked read'))
        return edited

    shown = bool(writes) or any(within_cutoff(stamp) for stamp in replies.list_times.values())
    later = later_change or any(not within_cutoff(stamp) for stamp in replies.list_times.values())
    return the_list.PreparedReplyRead(cutoff, shown, later, save, with_receipts)


CHANGE_TABLE_HEAD = ('<li class="link-head" data-link-head="" aria-hidden="true"><span>Change</span><span>On main</span>'
                     + '<span>ETA</span><span>Verdict</span></li>')
VERDICT_THUMBS = {
    'thumbs-up': ('<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/>'),
    'thumbs-down': ('<path d="M7 2v12"/><path d="M15 18.12 14 14h5.83a2 2 0 0 0 1.92-2.56l-2.33-8A2 2 0 0 0 17.5 2H4a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2.76a2 2 0 0 1 1.79 1.11L12 22a3.13 3.13 0 0 0 3-3.88Z"/>'),
}


def change_verdict_icon(name: str) -> str:
    if name == 'clapperboard':
        return page_frame.icon_svg(name)
    return ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
            + VERDICT_THUMBS[name] + '</svg>')


def change_verdict_cell(state: review_items.ReviewState,
                        action_pressed: page_frame.VerdictAction | review_page.NoMatchingVerdictAction,
                        backfill_words: str, actions: tuple[str, ...], identity: str, fault_route: str) -> str:
    selected = 'validate' if state is review_items.ReviewState.VALIDATING else action_pressed
    text = ''
    if backfill_words:
        selected = review_page.NoMatchingVerdictAction.ABSENT
        words = html.escape(backfill_words)
        text = f'<span class="change-verdict-text" title="{words}">{words}</span>'
    buttons: list[str] = []
    for action, label, icon in (('works', 'Works', 'thumbs-up'), ('not works', 'Does not work', 'thumbs-down'),
                                ('validate', 'Showrunner checks', 'clapperboard')):
        command = ('data-change-open="validate"' if action == 'validate' else f'data-change-verdict="{action}"')
        if action != 'validate':
            badge = review_items.ReviewState.DONE if action == 'works' else review_items.ReviewState.OPEN
            command += f' data-change-badge="{badge}"'
        pending = ' class="change-check-pending"' if action == selected == 'validate' else ''
        route = fault_route if action == 'not works' else ''
        disabled = ' aria-disabled="true"' if action not in actions else ''
        buttons.append(f'<span class="change-verdict-choice"><button type="button" {command}{pending}{route}{disabled}'
                       + f' id="change-{identity}-{icon}" aria-label="{label}"'
                       + f' aria-pressed="{str(selected == action).lower()}">{change_verdict_icon(icon)}</button>'
                       + f'<span class="change-verdict-tip" aria-hidden="true">{label}</span></span>')
    return '<div class="change-verdicts">' + ''.join(buttons) + text + '</div>'


def on_main_cell(merged: str, main: change_review.MainReader) -> str:
    """Say if the row's work is on main.

    A whole-item row stands for the work of a finished item, which is on main (nate, List 2929).
    A row of an item finished from Dec 16 on puts its finish time before the words: "2026-12-16 20:30 · whole item".
    """
    if merged.endswith(old_changes.WHOLE_ITEM):
        return ON_MAIN
    return ON_MAIN if main.on_main(merged) else NOT_ON_MAIN


CHANGE_FEEDBACK_LINE = '<small class="change-feedback">Your feedback is with the team.</small>'


class ChangeSummary(NamedTuple):
    title: str
    identity: str
    closed: bool
    marker: str
    feedback: bool


def review_disclosure(row: ChangeSummary | investigation.Investigation, content: str = "") -> str:
    feedback = ""
    if isinstance(row, ChangeSummary):
        if row.feedback:
            feedback = CHANGE_FEEDBACK_LINE
        anchor = f' id="change-{row.identity}"'
        title_class = ' class="change-closed"' if row.closed else ''
        label = row.marker
    else:
        anchor = title_class = ""
        label = f'<span class="investigation-state">{row.state.value.capitalize()}</span>'
    return (f'<details><summary{anchor}><span class="list-chevron" aria-hidden="true">›</span>'
            + f'<span{title_class}>{html.escape(row.title)}{feedback}</span>' + label + '</summary>' + content + '</details>')


def investigation_text(report: investigation.Investigation) -> Iterator[str]:
    return (f"<h4>{label}</h4>" + item_text_html(words, paragraphs=True, review_labels=True)
            for label, text in (("Question", report.question), ("Answer", report.answer))
            if (words := history_text(text)))


def investigation_box(reports: tuple[investigation.Investigation, ...], links: AnswerLinks) -> str:
    if not reports:
        return ""
    rows = (f"<li>{review_disclosure(report, ''.join(linked_html(text, links) for text in investigation_text(report)))}</li>"
            for report in reports)
    return ('<section class="list-investigations"><h3>Investigation</h3>'
            + '<ul class="link-table">' + ''.join(rows) + '</ul></section>')


def render_item_changes(item: list_records.ListItem, changes: ItemChangesSection, browser: change_page.ReviewBrowser | None,
                        unread: frozenset[str], members: staff.StaffSnapshot, *, definition: workflow.Definition) -> str:
    if not changes.items:
        # List 2963: every item shows the section; one line says why it has no change yet, or none at all.
        # A change that the page cannot read or that names another item is not known as withdrawn.
        all_withdrawn = changes.linked and changes.keys.issuperset(filter(review_items.change_key, item.reviews))
        words = change_reasons.ALL_WITHDRAWN if all_withdrawn else change_reasons.empty_line(item)
        line = f'<p class="change-empty">{html.escape(words)}</p>'
        revision = hashlib.sha256(line.encode()).hexdigest()[:16]
        return (f'<section class="list-changes" data-changes-revision="{revision}"><h3>Changes</h3>' + line
                + '</section>')
    rows: list[str] = []
    closed = 0
    # One reader for the item reads each repo's main tip once (Opus read point 6).
    main = change_review.MainReader()
    pending: dict[str, list_records.PageRequest] = {}
    for _, receipt in the_list.pending_change_feedback(item):
        _ = pending.setdefault(receipt.form_words, receipt)
    for change, target in changes.items:
        result = linked_validation_result(item, change)
        key = html.escape(change.key, quote=True)
        identity = html.escape(f'{target.keeper}-{target.item}-{change.key}', quote=True)
        state = review_page.linked_change_state(change)
        marker = new_answer_html(definition) if target.unread_questions or change.key in unread else ''
        actions = review_page.linked_change_actions(change) if browser is not None else ()
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        verdict = change_review.current_verdict(source.row)
        action = review_page.linked_verdict_action(change)
        backfill_closed = verdict.kind is change_review.ChangeVerdictKind.BACKFILL_CLOSED
        works = state is review_items.ReviewState.DONE and action is page_frame.VerdictAction.WORKS
        is_closed = backfill_closed or works
        closed += is_closed
        # List 2607: read from main; a change added before its push shows not yet until main has the merge.
        on_main = on_main_cell(source.row.get('Merged', ''), main) + NO_ETA
        fault_receiver = change_browser.receiver_field(change_browser.receiver_names(members, target.fault_recipients))
        fault_route = f' data-send-receiver="{html.escape(fault_receiver, quote=True)}"' if fault_receiver else ''
        fields = (html.escape(json.dumps(review_page.linked_change_fields(change, target, browser)), quote=True)
                  if browser is not None else '')
        verdict_cell = change_verdict_cell(state, action, verdict.words if backfill_closed else '', actions,
                                          identity, fault_route)
        press = pending.get(change.key)
        feedback = press is not None and the_list.feedback_with_team(press, source.row)
        disclosure = review_disclosure(ChangeSummary(change.title, identity, is_closed, marker, feedback))
        rows.append(f'<li data-studio-change="{key}">' + disclosure + on_main + verdict_cell
                    + '<div data-change-card></div>'
                    + f'<form hidden data-change-quick="{fields}"></form>'
                    + '<span class="change-notice" role="status" data-change-notice hidden></span>'
                    + result + '</li>')
    body = '<ul class="link-table change-table">' + CHANGE_TABLE_HEAD + ''.join(rows) + '</ul>'
    revision = hashlib.sha256(body.encode()).hexdigest()[:16]
    return (f'<section class="list-changes" data-changes-revision="{revision}">'
            + f'<h3>Changes · {closed} of {len(rows)} closed</h3>' + body + '</section>')


def item_changes(entry: ListRecord, changes: ReviewRecords) -> ItemChangesSection:
    return _linked_changes(entry.keeper, entry.item, changes)


def _linked_changes(keeper: staff.StaffId, item: list_records.ListItem | list_records.ListSummary,
                    changes: ReviewRecords) -> ItemChangesSection:
    return ItemChangesSection(tuple(
        (change, target) for key in item.reviews if (change := changes.get(key)) is not None
        if (target := review_actions.linked_change_target(keeper, item, change)) is not None))


def change_card_browser(root: Path) -> change_page.ReviewBrowser | None:
    try:
        return change_page.ReviewBrowser(*change_browser.browser_manifest(root / change_page.CONSOLE_FOLDER))
    except FileNotFoundError:
        return None


def linked_change_card(root: Path, address: str, key: str) -> str:
    members = staff.snapshot()
    zone = user_zone()
    with change_store.named((key,)):
        change = review_page.read_linked_changes(root, {key}, members, zone=zone).get(key)
        browser = change_card_browser(root)
        if change is None or browser is None:
            raise review_items.ReviewRecordMissing('This change is unavailable.')
        target = review_actions.read_linked_change_target(address, change)
        assets: dict[str, str] = {}
        review_page.retain_asset(change, assets)
        return review_page.details(change, review_page.ReviewBodyInputs(
            browser, members, conf.read('review_links').whole('review_words_rows'), assets, zone,
            staff_names.StaffNames(members), linked_change=target), list_copy=review_page.list_review_copy(change))


def answer_state_text(item: list_records.ListItem, names: staff_names.StaffNames, keeper: staff.StaffId) -> str:
    """Item 1029: the status of a question item says the state of its answer, never the question again.

    List 2495: the newest answer gives the name, from a filed exchange or a List question.
    The log row of that answer shows its time, so the status shows no time.
    """
    answers: list[tuple[datetime | None, str]] = []
    for exchange in item.filed_exchanges:
        if isinstance(exchange.answer, list_exchange.ExchangeAnswer):
            actor = exchange.answerer
            who = actor.name if isinstance(actor, list_exchange.RecordedAnswerer) else owner_name(names.members, staff.StaffId(actor))
            stamp = exchange.answer.time if isinstance(exchange.answer.time, datetime) else None
            answers.append((stamp, who))
    sources = {change.what.question_id: the_list.source_without_clock(change.source)
               for change in item.log if isinstance(change.what, list_records.QuestionAnswered)}
    for question in item.questions:
        if question.answer is not None:
            source = sources.get(question.question_id, question.recipient_id(keeper))
            stamp = datetime.fromisoformat(question.answer.answered_at).astimezone(UTC)
            answers.append((stamp, owner_name(names.members, staff.StaffId(source))))
    if not answers:
        return ""
    dated = [(stamp, who) for stamp, who in answers if stamp is not None]
    _, who = max(dated, key=lambda answer: answer[0]) if dated else answers[-1]
    return f"Answered by {who}."


def answer_line_shown(item: list_records.ListItem, visibility: list_question_delivery.WaitingForAnswer
                      | list_question_delivery.QuestionAttention) -> bool:
    """Tell if the card shows the line that names who will answer."""
    return isinstance(visibility, list_question_delivery.WaitingForAnswer) and not awaits_check(item)


def new_item_reasons(entry: ListRecord, visibility: list_question_delivery.WaitingForAnswer
                     | list_question_delivery.QuestionAttention, members: staff.StaffSnapshot) -> NewItemReasons:
    """Read which agent the card names for what nate sent from New item."""
    if not the_list.has_answer_route(entry.item):
        return SAVED_REASONS
    line_shown = answer_line_shown(entry.item, visibility)
    agents = {} if line_shown else the_list.new_item_report_agents(entry.item, entry.keeper, members)
    return NewItemReasons(frozenset(review_submissions.answer_reason(row.name) for row in members.rows), line_shown,
                          {key: review_submissions.answer_reason(owner_name(members, agent)) for key, agent in agents.items()})


def shown_reason(reason: str, origin: new_item_dialog.SubmissionOrigin, key: str, reasons: NewItemReasons) -> str:
    """Return the waiting reason that the card shows for the record with this key. A blank text shows no reason."""
    if reason not in reasons.saved or not isinstance(origin, new_item_dialog.ReviewSubmission):
        return reason
    return "" if reasons.line_shown else reasons.by_record.get(key, reason)


def linked_card_reason(review: review_items.ReviewItem, members: staff.StaffSnapshot) -> str:
    """Return the waiting reason for the linked card of a record. That card has no line that names who will answer.

    A report with no orders names the recipient of the newest open List question, because that question replaces the report.
    A record with no List item, or one that cannot be read, keeps its saved reason.
    """
    source, origin = review.source, review_items.submission_origin(review)
    if (review.state is not review_items.ReviewState.WAITING or not isinstance(origin, new_item_dialog.ReviewSubmission)
            or not isinstance(source, (review_items.InvestigationSource, review_items.ProposalSource))):
        return review.waiting_why
    try:
        if (place := review_submissions.record_place(review_items.source_path(review), source.record, origin)) is None:
            return review.waiting_why
        keeper, identity = place
        entry = ListRecord(keeper, list_records.load(keeper, identity))
        reasons = new_item_reasons(entry, list_question_delivery.QuestionAttention(), members)
        if review.key not in reasons.by_record and (asked := open_question_recipients(entry, newest_first=True)):
            reasons = replace(reasons, by_record={review.key: review_submissions.answer_reason(owner_name(members, asked[0]))})
    except the_list.RECORD_FAULTS as error:
        print(f"list_page: {review.key}: waiting reason: {error}", file=sys.stderr)
        return review.waiting_why
    return shown_reason(review.waiting_why, origin, review.key, reasons)


def investigation_history(entry: ListRecord, key: str, today: datetime, names: staff_names.StaffNames,
                          rows: list[tuple[datetime, str]], link: Callable[[str], str], reasons: NewItemReasons,
                          *, show_report: bool) -> list[str]:
    """Show one moved report and put its original owner and events in the item log."""
    item = entry.item
    sections: list[str] = []
    record = investigation.item_record(item, entry.destination, key, read_proof=False)
    report = investigation.investigation_report(item, key)
    if show_report and report is not list_records.ask_report(item):
        sections.append(review_page.section(report.kind.value, report.words))
    if record.question != report.words:
        sections.append(review_page.section("Question", record.question))
    source = (f"submission/{record.kind}/{record.submission.request_id}"
              if isinstance(record.submission, new_item_dialog.ReviewSubmission) else key)
    filed_answers = {exchange.answer.text for exchange in item.filed_exchanges
                     if exchange.source_key == source and isinstance(exchange.answer, list_exchange.ExchangeAnswer)}
    if record.answer and record.answer not in filed_answers:
        sections.append(review_page.answer_section(record.answer))
    if isinstance(record.submission, new_item_dialog.ReviewSubmission):
        sections.append(review_page.submission_assets(
            key, record.submission, failure=item_details.screenshot_failure(key)))
    if record.state is investigation.InvestigationState.OPEN and (
            reason := shown_reason(record.waiting_why, record.submission, key, reasons)):
        sections.append(review_page.waiting_reason_html(reason))
    zone = user_zone()
    filed = review_items.aware(datetime.fromisoformat(record.filed), zone)
    prefix = html.escape(key, quote=True)
    owner = names.html(record.source_owner, names.members.page_name(record.source_owner))
    body = f" <small>— {owner}</small>" + item_text_html(record.title)
    rows.append((filed, log_row(prefix, filed, link(body), today)))
    for index, event in enumerate(record.log):
        if event.words.startswith("Answer: ") and event.words[8:] in filed_answers | {record.answer}:
            continue
        speaker = names.html(event.who, names.members.page_name(event.who))
        body = f" <small>— {speaker}</small>" + pasted_image.render_joined_words(
            event.words, lambda words: item_text_html(words, paragraphs=True))
        moment = review_items.aware(event.time, zone)
        rows.append((moment, log_row(f"{prefix}-{index}", moment, link(body), today)))
    return sections


def progress_fields(item: list_records.ListItem, progress: ListProgress, today: datetime,
                    names: staff_names.StaffNames, definition: workflow.Definition, link: Callable[[str], str]) -> str:
    question = the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY
    return ''.join(
        f'<section class="list-field-{field}"><h3>'
        + ('How to try' if field == "next_step" and awaits_check(item) else FIELD_LABELS[field]) + '</h3>'
        + link(progress.next_step_html() if field == "next_step"
               else field_html(field, value, today, names, definition=definition))
        + '</section>'
        for field, value in (("next_step", item.next_step), ("done_when", item.done_when))
        if (field != "next_step" or next_step_in_panel(item))
        and (value or not (question or the_list.closed_import(item))))


def delivery_html(entry: ListRecord, delivered: tuple[str, ...], link: Callable[[str], str]) -> str:
    """Read each delivery line as one text."""
    item = entry.item
    study = delivered_study(entry)
    report_url = the_list.study_report_link(item) if study else ""
    lines: list[str] = []
    for line in delivered:
        label, _, text = line.partition(": ")
        if report_url and label == "Proof":
            continue
        lines.append(f'<p><span>{html.escape(label)}</span><span>{html.escape(text)}</span></p>')
    if report_url:
        report_text = item.proofs[-1].words
        anchor = html.escape(report_text)
        if report_url.lower().startswith(("http://", "https://")):
            before, _, after = report_text.partition(report_url)
            anchor = html.escape(before) + item_url_html(report_url, report_url) + html.escape(after)
        lines.append('<p><span>Report</span><span>' + anchor + '</span></p>')
    return ('<section class="list-done" data-list-done><p class="list-done-mark"><span>✓ Done</span></p>'
            + ''.join(map(link, lines)) + '</section>') if lines else ''


def detail_panel(entry: ListRecord, sections: str, today: datetime, names: staff_names.StaffNames,
                 replies: UnreadItemReplies, progress: ListProgress, asks: str = "",
                 *, latest_answer: str = "", schedule: DisplayedSchedule = list_records.NoSchedule.UNSET, linked_items: str = "",
                 changes_html: str = '', change_keys: frozenset[str] = NO_CHANGE_KEYS, description: str = '',
                 links: ListLinks | None = None,
                 pictures: PictureLinkAccess | ListPictureLinks = ListPictureLinks.ADDRESSES_ONLY,
                 failed_questions: frozenset[str] = NO_FAILED_QUESTIONS, report_evidence: str = '',
                 investigations: tuple[investigation.Investigation, ...] = (), plan_shown: bool = False,
                 reasons: NewItemReasons = SAVED_REASONS, definition: workflow.Definition) -> str:
    """Show one column: the newest status or question first, the fields, the buttons, then the folded log.

    Items 1029-1031, 1084 and 1087: the body shows no State and no ETA; the row shows them.
    """
    links = ListLinks.loaded(entry.keeper) if links is None else links
    item = entry.item
    question = the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY
    answer_links = AnswerLinks(entry.keeper, links, item.number)
    cards = filed_exchange_cards(item, today, names, replies.list_ids, change_keys=change_keys,
                                 answer_links=answer_links)
    if question:
        for change in item.log:
            feedback = change.what
            if isinstance(feedback, list_records.PageFeedback) and feedback.action == "not-applied":
                markup = (f'<section class="list-question"><h3>nate · {time_html(change.time, today)}</h3>'
                          + linked_html(item_text_html(feedback.words, paragraphs=True), answer_links) + '</section>')
                cards.append(QuestionCard(markup, change.time, True, ()))
    link = partial(linked_html, links=answer_links)
    shown_cards, logged_rows = shown_question_cards(cards)
    evidence_sections = [report_evidence]
    if item.record_details and (plan_shown or not item.display_only):
        for key in investigation.moved_keys(item):
            evidence_sections.extend(investigation_history(entry, key, today, names, logged_rows, link, reasons, show_report=True))
    to_nate = item.question_kind is list_records.QuestionItemKind.TO_NATE
    shown_filed_answers = {card.filed_answer for card in cards if question and card.filed_answer is not None}
    show_list_questions = (question and isinstance(schedule, list_records.NoSchedule)
                           and (item.state is not list_records.ItemState.CLOSED or bool(replies)))
    log = item_log(entry, today, names, replies.list_ids, extra_rows=logged_rows, link=link, holders=history_links.holders(item),
                   shown_filed_answers=shown_filed_answers, show_list_questions=show_list_questions, definition=definition)
    log_id = 'log-' + entry.key.replace('/', '-')
    asked = asked_words(item)
    latest_status = progress.latest_status
    status_time = progress.status_time if isinstance(progress.status_time, datetime) else None
    followup_open = question and the_list.has_open_followup(item)
    answered_by = question and not followup_open and (not latest_status.strip()
                                                      or repeats_question(latest_status, asked))
    if answered_by:
        latest_status = answer_state_text(item, names, entry.keeper)
        status_time = None
    delivered = the_list.delivered_status_lines(item)
    filed = list_records.ask_report(item)
    duplicate_status = bool(delivered) or (isinstance(filed, list_records.ListReport)
                                           and latest_status.strip() == filed.words.strip())
    newest_card = max((card.time for card in shown_cards if card.time is not None), default=None)
    # Item 1087: a question that is newer than the status takes the first place alone.
    question_is_newest = newest_card is not None and (status_time is None or newest_card > status_time)
    stale_status = followup_open and (status_time is None or question_is_newest)
    created = item_created_text(item.opened, today.tzinfo)
    created_line = f'<span class="list-created">{html.escape(created)}</span>' if created else ''
    status = ''
    # List 1678: an answer card replaces a status that only repeats it; a status with new facts stays.
    shown_answers = tuple(card.answer_text for card in shown_cards if card.has_answer)
    lead_has_answer = (question and not answered_by
                       and repeats_answer(latest_status, (*shown_answers, *asked) if shown_answers else ()))
    if (latest_status and not duplicate_status and not stale_status and not lead_has_answer
            and not (question_is_newest and not question)):
        stamp = " · " + time_html(status_time, today) if status_time is not None else ""
        status = ('<section class="list-field-latest_status list-lead"><div class="list-status-heading">'
                  + f'<h3>{FIELD_LABELS["latest_status"]}{stamp}</h3>' + created_line + '</div>'
                  + linked_html(field_html("latest_status", latest_status, today, names, definition=definition), answer_links)
                  + '</section>')
    fields = progress_fields(item, progress, today, names, definition, link)
    # Item 1029: the question card shows the question, so the description does not repeat it.
    if repeats_question(the_list.item_description(item), asked) and any(
            exchange.source is not list_exchange.Source.LIST and exchange.source_key not in change_keys
            for exchange in item.filed_exchanges):
        description = ''
    report = ''
    if isinstance(filed, list_records.ListReport) and the_list.item_description(item).strip() != filed.words.strip():
        heading = change_page.filing_words_heading(filed.kind.value, the_list.item_filing(item), names)
        report = review_page.section(heading, filed.words)
    investigation_keys = frozenset(investigation.investigation_record_key(report) for report in investigations)
    if item.record_details:
        investigation_keys = investigation_keys.union(investigation.moved_keys(item))
    item_links = investigation_box(investigations, answer_links) + item_links_html(
        entry, log, progress.next_step, pictures, investigation_keys, definition)
    exchanges = unapplied_saves.note_html(entry.keeper, item.id)
    exchanges += ''.join(card.markup for card in shown_cards if not card.unread)
    if replies:
        exchanges += unread_reply_block(entry, replies, shown_cards, today, answer_links, names)
    if to_nate and isinstance(schedule, list_records.NoSchedule) and item.state is not list_records.ItemState.CLOSED:
        exchanges += pending_followup_cards(item, today, failed_questions, answer_links)
    unread_list_answer = any(isinstance(identity, str) for identity in replies.list_ids)
    lead = (exchanges + status) if question_is_newest or question or unread_list_answer else (status + exchanges)
    fingerprint = f' data-question-update="{the_list.question_update_fingerprint(item, change_keys)}"' if question else ''
    done = delivery_html(entry, delivered, link)
    history = log.markup
    count = history.count(' data-log-index="')
    parked = the_list.parking_active(item.parked_until, today) and not the_list.asked_after_park(item)
    reply = item_reply(item, parked=parked, unread_reply=bool(replies),
                       open_question=the_list.has_open_question(item),
                       open_ask=bool(the_list.needs_me_asks(item, names.members)),
                       agent_question=the_list.question_needs_nate(item))
    needs_me = "" if reply.state_pill is not None else needs_me_html(item)
    if FEEDBACK_FORM not in sections:
        sections += '<p role="status" data-send-status hidden></p>'
    return ('<div class="list-panel list-panel-column"><div>' + ('' if status else created_line)
            + linked_html(needs_me, answer_links) + done + linked_html(report, answer_links)
            + "".join(linked_html(text, answer_links) for text in evidence_sections if text) + asks
            + '<div class="list-lead-cards">' + latest_answer + lead + '</div>'
            + '<div class="list-item-fields">' + description + from_question_html(entry, links, today, names) + fields
            + '</div>' + changes_html + linked_items + item_links
            + f'<div data-list-item-content{fingerprint}>' + sections + '</div>'
            + page_frame.counted_fold_html(f'{log_id}-panel', 'Log', count,
                                           record_table.log_panel(html.escape(log_id, quote=True), history))
            + '</div></div>')


CHECKING_REVIEWS = f'<small data-list-review-summary="{REVIEW_UNAVAILABLE}">Checking linked reviews…</small>'


class LinkedReviewRead(StrEnum):
    FROM_DISK = "read from disk"
    AFTER_RENDER = "read after the first render"


type ReviewRecords = Mapping[str, review_items.ReviewItem]
type ImmediateReviewRecords = ReviewRecords | Literal[LinkedReviewRead.FROM_DISK]
type ReviewDisplay = ReviewRecords | Literal[LinkedReviewRead.AFTER_RENDER]


def _found_review_details(item: list_records.ListItem, reviews: ReviewRecords) -> tuple[bool, ...]:
    """Tell which linked reviews have a known status. A Proposal whose file was removed counts as Done."""
    return tuple(key in reviews or removed_proposal(key) for key in review_detail_keys(item))


def read_linked_reviews(root: Path, *, members: staff.StaffSnapshot, sources: list[Path] | None = None,
                        history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL,
                        keys: frozenset[str] | None = None,
                        kinds: tuple[review_items.ReviewType, ...] = review_items.REVIEW_TYPES,
                        opened: Sequence[list_records.ScannedListRow] = ()) -> list[review_items.ReviewItem]:
    """Read the Review records without assigning IDs to legacy questions."""
    if keys is not None:
        stamps = sources if isinstance(sources, review_items.ReviewSourceStamps) else review_items.LinkedReviewSourceStamps()
        return review_page.read_requested_list_reviews(root, keys, members, user_zone(), stamps, history_scope, opened=opened)
    return review_items.read(root, members=members, sources=sources, history_scope=history_scope, kinds=kinds)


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
    keys: frozenset[str] | None
    stamps: Mapping[Path, record_store.FileStamp]
    records: tuple[review_items.ReviewItem, ...]
    completed_questions: frozenset[str] = frozenset()
    view: record_store.ListView = field(default_factory=record_store.list_view)

    def current(self, root: Path, members: staff.StaffSnapshot, zone: ZoneInfo, keys: frozenset[str] | None) -> bool:
        return (self.root == root and self.members == members and self.zone == zone and self.keys == keys
                and self.view == record_store.list_view() and review_sources_current(self.stamps))


def _history_question_keys(keys: Iterable[str], reviews: Iterable[review_items.ReviewItem]) -> frozenset[str]:
    """Name the Questions for the full history read: an open copy can be in a folder that only the history names."""
    found = {item.key for item in reviews if item.state is not review_items.ReviewState.DONE}
    return frozenset(key for key in keys if key not in found and key.startswith('question/'))


def _with_history(reviews: Iterable[review_items.ReviewItem],
                  full: Sequence[review_items.ReviewItem]) -> tuple[review_items.ReviewItem, ...]:
    covered = {item.key for item in full}
    return (*(item for item in reviews if item.key not in covered), *full)


def read_opened_reviews(root: Path, members: staff.StaffSnapshot, keys: frozenset[str],
                        opened: Sequence[list_records.ScannedListRow]) -> tuple[review_items.ReviewItem, ...]:
    """Read the reviews of one item. The Git history is slow, so only a Question that the checkout does not show reads it."""
    reviews = read_linked_reviews(root, members=members, keys=keys, opened=opened,
                                  history_scope=record_store.HistoryScope.CHECKOUT)
    if not (history_keys := _history_question_keys(keys, reviews)):
        return tuple(reviews)
    return _with_history(reviews, read_linked_reviews(root, members=members, keys=history_keys, opened=opened))


class LinkedReviewCache:
    """Reuse the checkout and full history reads while their sources match."""

    def __init__(self, question_queue: review_items.QuestionQueueCache | review_items.QuestionQueueRead
                 = review_items.QuestionQueueRead.FROM_DISK) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._question_queue: review_items.QuestionQueueCache | review_items.QuestionQueueRead = question_queue
        self.projection: LinkedReviewProjection | Literal[LinkedReviewRead.FROM_DISK] = LinkedReviewRead.FROM_DISK
        self._history: LinkedReviewProjection | Literal[LinkedReviewRead.FROM_DISK] = LinkedReviewRead.FROM_DISK

    def read(self, root: Path, members: staff.StaffSnapshot, *, keys: frozenset[str] | None = None,
             sources: review_items.LinkedReviewSourceStamps | None = None) -> tuple[review_items.ReviewItem, ...]:
        """Keep the ordered candidates from the applicable history scope."""
        with self._lock:
            reads = sources if sources is not None else review_items.LinkedReviewSourceStamps()
            projection = self.projection
            zone = user_zone()
            if isinstance(projection, LinkedReviewProjection) and projection.current(root, members, zone, keys):
                reviews = projection.records
                completed = projection.completed_questions
            else:
                self.projection = LinkedReviewRead.FROM_DISK
                self._history = LinkedReviewRead.FROM_DISK
                reviews, stamps, completed = self._read_checkout(root, members, zone, reads, keys)
                if stamps is not None:
                    self.projection = LinkedReviewProjection(root, members, zone, keys, stamps, reviews, completed)

            # The key of a Proposal holds its path.
            history_keys = _history_question_keys((keys or frozenset()) - completed, reviews)
            if not history_keys:
                return reviews
            history = self._history
            if isinstance(history, LinkedReviewProjection) and history.current(root, members, zone, history_keys):
                full = history.records
            else:
                self._history = LinkedReviewRead.FROM_DISK
                full, stamps = self._read_disk(root, members, record_store.HistoryScope.ALL, reads, history_keys)
                if stamps is not None:
                    self._history = LinkedReviewProjection(root, members, zone, history_keys, stamps, full)
            return _with_history(reviews, full)

    def _read_checkout(self, root: Path, members: staff.StaffSnapshot, zone: ZoneInfo,
                       sources: review_items.LinkedReviewSourceStamps, keys: frozenset[str] | None
                       ) -> tuple[tuple[review_items.ReviewItem, ...], Mapping[Path, record_store.FileStamp] | None,
                                  frozenset[str]]:
        queue = self._question_queue
        if keys and isinstance(queue, review_items.QuestionQueueCache) and any(key.startswith('question/') for key in keys):
            completed = queue.completed_links(members, zone, keys, sources)
            if completed.keys:
                order = review_items.ordered(
                    review_items.with_later(list(completed.candidates), sources, zone=zone), sources, zone)
                resolved = [item for item in order if item.key in completed.keys]
                records = review_items.apply_page_handoffs(resolved, zone, sources=sources, members=members)
                remaining = keys - completed.keys
                if remaining:
                    other, stamps = self._read_disk(root, members, record_store.HistoryScope.CHECKOUT, sources, remaining)
                    return (*records, *other), stamps, completed.keys
                stamps = dict(sources.before_read) if not sources.notices else None
                return tuple(records), stamps, completed.keys
        records, stamps = self._read_disk(root, members, record_store.HistoryScope.CHECKOUT, sources, keys)
        return records, stamps, frozenset()

    @staticmethod
    def _read_disk(root: Path, members: staff.StaffSnapshot, history_scope: record_store.HistoryScope,
                   sources: review_items.LinkedReviewSourceStamps, keys: frozenset[str] | None
                   ) -> tuple[tuple[review_items.ReviewItem, ...], Mapping[Path, record_store.FileStamp] | None]:
        sources.extend((root, record_store.list_root(), conf.path('change_review'), conf.path('production')))
        items = read_linked_reviews(root, members=members, sources=sources, history_scope=history_scope, keys=keys)
        stamps = dict(sources.before_read) if not sources.notices and review_sources_current(sources.before_read) else None
        return tuple(items), stamps


def linked_review_rows(root: Path, members: staff.StaffSnapshot, records: ImmediateReviewRecords,
                       items: Iterable[list_records.ListItem], *, defer_missing: bool = False,
                       disk_cache: LinkedReviewCache | None = None,
                       sources: review_items.LinkedReviewSourceStamps | None = None,
                       original_questions: Iterable[str] | None = None) -> list[ReviewRecords]:
    """Give each List item the Review copies it links to."""
    requests = (review_page.ListReviewKeys.for_items((item,)) for item in items) if original_questions is None else (
        review_page.ListReviewKeys.for_items((item,), original_question=key)
        for item, key in zip(items, original_questions, strict=True))
    return requested_review_rows(root, members, records, requests, defer_missing=defer_missing, disk_cache=disk_cache,
                                 sources=sources)


def requested_review_rows(root: Path, members: staff.StaffSnapshot, records: ImmediateReviewRecords,
                          requests: Iterable[review_page.ListReviewKeys], *, defer_missing: bool = False,
                          disk_cache: LinkedReviewCache | None = None,
                          sources: review_items.LinkedReviewSourceStamps | None = None) -> list[ReviewRecords]:
    def read(keys: frozenset[str]) -> Iterable[review_items.ReviewItem]:
        if disk_cache is not None:
            yield from disk_cache.read(root, members, keys=keys, sources=sources)
            return
        reads = sources if sources is not None else review_items.LinkedReviewSourceStamps()
        yield from read_linked_reviews(root, members=members, sources=reads, keys=keys)

    published: ReviewRecords = {} if records is LinkedReviewRead.FROM_DISK else records
    mode = review_page.ListReviewReadMode.FILL_MISSING
    if defer_missing and records is not LinkedReviewRead.FROM_DISK:
        mode = review_page.ListReviewReadMode.PUBLISHED_ONLY
    rows = review_page.resolve_list_review_rows(published, requests, read=read, members=members, mode=mode)
    return [{review_page.review_key(key): item for key, item in row.items()} for row in rows]


def linked_reviews(root: Path, members: staff.StaffSnapshot, records: ImmediateReviewRecords,
                   item: list_records.ListItem, *, defer_missing: bool = False,
                   disk_cache: LinkedReviewCache | None = None) -> ReviewRecords:
    return linked_review_rows(root, members, records, (item,), defer_missing=defer_missing, disk_cache=disk_cache)[0]


def validation_result(report: list_records.ListReport, number: int, review: review_items.ReviewItem) -> str:
    if report.kind is list_records.ReportKind.VALIDATION and (
            problem := review_items.validation_problem(review, number, report.validation_log)):
        return review_page.section('Validation result', problem)
    return ''


def _report_review_details(item: list_records.ListItem, reviews: ReviewRecords, *,
                           change_keys: frozenset[str] = NO_CHANGE_KEYS) -> tuple[str, ...]:
    for report in list_records.item_reports(item):
        if report.evidence_key in change_keys or (review := reviews.get(report.evidence_key)) is None:
            continue
        if (isinstance(review.source, review_items.ChangeSource)
                and report.evidence_key in item.record_details and change_store.moved()):
            if result := linked_validation_result(item, review):
                return (result,)
            continue
        words = review_items.list_reply(review)
        if isinstance(source := review.source, review_items.InvestigationSource) and words == source.record.answer:
            # The report already shows the native investigation answer.
            words = ''
        details = tuple(text for text in (review_page.answer_section(words) if words else '',
                                          validation_result(report, item.number, review)) if text)
        if details:
            return details
    return ()


def question_screenshot(item: list_records.ListItem, submission: new_item_dialog.ReviewSubmission) -> str:
    """Find the screenshot that a moved Question received as a message."""
    if review_submissions.PAGE_SCREENSHOT in submission.images:
        return ""
    notice = the_list.feedback_requests(item).get("screenshot/" + submission.request_id)
    if notice and notice.action == "moved-form":
        name = Path(notice.words.rpartition("\n")[2]).name
        if review_submissions.PASTED_IMAGE_NAME.fullmatch(name):
            return f"{pasted_image.PATH}?name={name}"
    return ""


def report_evidence(item: list_records.ListItem, reviews: ReviewDisplay) -> str:
    native = item.native_question
    if (isinstance(native, list_records.NativeQuestionItem) and item.question_kind is list_records.QuestionItemKind.FROM_NATE
            and item.question_registration):
        try:
            registration = update_registration.read_question_metadata(item.id, item.question_registration)
            if "review_submission" not in registration.fields:
                return ""
            submission = new_item_dialog.read_submission(registration.fields["review_submission"])
        except (ValueError, TypeError, KeyError) as error:
            print(f"list_page: {item.id}: Question attachments: {error}", file=sys.stderr)
            return ""
        key = f"question/{registration.owner}/{item.id}.md"
        return review_page.submission_assets(key, submission, failure=item_details.screenshot_failure(native.source_key),
                                             screenshot_url=question_screenshot(item, submission))
    report = list_records.ask_report(item)
    if isinstance(report, list_records.ListReport) and reviews is not LinkedReviewRead.AFTER_RENDER:
        if item.record_details and any(key in (report.evidence_key, report.original_evidence_key)
                                       for key in investigation.moved_keys(item)):
            return ""
        return review_page.list_report_evidence(report, reviews, item_details.screenshot_failure(report.evidence_key))
    return ''


def linked_validation_result(item: list_records.ListItem, change: review_items.ReviewItem) -> str:
    """Show the result of the latest check for this change."""
    source = change.source
    assert isinstance(source, review_items.ChangeSource)
    if change.key in item.record_details and change_store.moved():
        details = cast(new_records.ChangeDetails, item.record_details[change.key])
        if change_store.pending_validation(details):
            return ''
        for report in list_records.item_reports(item):
            if report.kind is list_records.ReportKind.VALIDATION and report.evidence_key == change.key:
                return validation_result(report, item.number, change)
    log = review_events.decode(source.row.get('Review log', ''))
    for index in range(len(log) - 1, -1, -1):
        event = log[index]
        if event.who == 'nate' and event.words.partition(':')[0] == 'validate':
            problem = review_items.validation_problem(change, item.number, review_items.ValidationLogStart(index + 1))
            return review_page.section('Validation result', problem) if problem else ''
    for report in list_records.item_reports(item):
        if report.kind is list_records.ReportKind.VALIDATION and report.evidence_key == change.key:
            return validation_result(report, item.number, change)
    return ''


def waiting_reasons(item: list_records.ListItem, reviews: ReviewRecords, change_keys: frozenset[str],
                    reasons: NewItemReasons = SAVED_REASONS) -> Iterator[str]:
    """Show each reason that a linked review waits. Show the same reason one time."""
    shown = dict.fromkeys(shown_reason(review.waiting_why, review_items.submission_origin(review), key, reasons)
                          for key in review_detail_keys(item, change_keys=change_keys)
                          if (review := reviews.get(key)) is not None
                          and review.state is review_items.ReviewState.WAITING)
    return (review_page.waiting_reason_html(reason) for reason in shown if reason)


def review_links(item: list_records.ListItem, reviews: ReviewDisplay, today: datetime, answer_links: AnswerLinks, *,
                 change_keys: frozenset[str] = NO_CHANGE_KEYS, reasons: NewItemReasons = SAVED_REASONS) -> str:
    links = ''
    if reviews is not LinkedReviewRead.AFTER_RENDER:
        if keys := tuple(key for key in linked_review_keys(item) if key not in change_keys):
            cards = (review_card(identity, reviews) for identity in keys)
            links = ('<p>' + review_summary(item, reviews, today, change_keys=change_keys)
                     + '</p><p>' + ' · '.join(cards) + '</p>')
        links += "".join(linked_html(reason, answer_links) for reason in waiting_reasons(item, reviews, change_keys, reasons))
        links += "".join(linked_html(text, answer_links) for text in _report_review_details(item, reviews, change_keys=change_keys))
    return '<div data-list-review-links>' + links + '</div>'


def item_visibility(entry: ListRecord, status: change_page.DeliveryStatus
                    ) -> list_question_delivery.WaitingForAnswer | list_question_delivery.QuestionAttention:
    """Read whether an open item waits for an answer to nate."""
    item = entry.item
    return (list_question_delivery.question_visibility(entry.keeper, item, status)
            if the_list.has_open_question(item)
            else list_question_delivery.QuestionAttention())


@record_store.shared_record_folders()
@change_store.session
def render_review_updates(root: Path, members: staff.StaffSnapshot, review_records: ImmediateReviewRecords, *,
                          disk_cache: LinkedReviewCache | None = None) -> str:
    """Render Review links and report details for items on the List."""
    failures = record_store.RecordReadFailures()
    entries = [entry for entry in records(sources=failures) if review_detail_keys(entry.item)]
    notice = list_read_notice(f'List record {path.name}' for path in sorted(failures.unavailable))
    if not entries:
        return notice
    sources = review_items.LinkedReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
    reviews_by_row = linked_review_rows(root, members, review_records, (entry.item for entry in entries),
                                       disk_cache=disk_cache, sources=sources)
    today, status = the_list.now(), change_page.DeliveryStatus(root)
    changes = review_page.read_linked_changes(root, {key for entry in entries for key in entry.item.reviews},
                                             members, zone=user_zone(), sources=sources)
    updates: list[str] = []
    read_links = cache(ListLinks.loaded)
    for entry, reviews in zip(entries, reviews_by_row, strict=True):
        found = _found_review_details(entry.item, reviews) if sources.notices else (True,)
        if not any(found):
            continue
        incomplete = not all(found)
        flag = ' data-list-review-read-incomplete' if incomplete else ''
        change_keys = item_changes(entry, changes).keys
        updates.append(f'<template data-list-review-key="{record_table.identity_attribute(entry.key)}"'
                       + f' data-list-review-version="{review_version(entry.item)}"{flag}>'
                       + '<span data-list-review-summary>'
                       + review_summary(entry.item, reviews, today, change_keys=change_keys) + '</span>'
                       + review_links(entry.item, reviews, today, AnswerLinks(entry.keeper, read_links(entry.keeper), entry.item.number),
                                      change_keys=change_keys,
                                      reasons=new_item_reasons(entry, item_visibility(entry, status), members))
                       + '</template>')
    if sources.notices:
        updates.append('<template data-list-review-read-error></template>')
    updates.append(notice)
    return ''.join(updates)


@record_store.shared_record_folders()
@change_store.session
def render_closed_review_updates(root: Path, members: staff.StaffSnapshot, *,
                                 disk_cache: LinkedReviewCache | None = None) -> str:
    """Render the linked Review status of the Closed rows from their projections."""
    rows = [(row.summary, row.closed["review_keys"], row.studio.facts["review_version"])
            for row in the_list.list_projections().rows
            if row.closed is not the_list.NoClosedRow.OPEN and row.closed["review_keys"]
            and not the_list.projected_import(row.summary.keeper, row.summary.id, row.studio.facts)]
    if not rows:
        return ''
    sources = review_items.LinkedReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
    changes = review_page.read_linked_changes(root, {key for summary, _, _ in rows for key in summary.reviews},
                                             members, zone=user_zone(), sources=sources)
    linked = [_linked_changes(summary.keeper, summary, changes).keys for summary, _, _ in rows]
    shown = [tuple(key for key in keys if key not in changed)
             for (_, keys, _), changed in zip(rows, linked, strict=True)]
    reviews_by_row = requested_review_rows(root, members, LinkedReviewRead.FROM_DISK,
                                          (review_page.ListReviewKeys(frozenset(), frozenset(keys)) for keys in shown),
                                          disk_cache=disk_cache, sources=sources)
    today = the_list.now()
    updates: list[str] = []
    for (summary, _, version), keys, reviews in zip(rows, shown, reviews_by_row, strict=True):
        updates.append(f'<template data-list-review-key="{record_table.identity_attribute(summary.key)}"'
                       + f' data-list-review-version="{html.escape(version, quote=True)}">'
                       + '<span data-list-review-summary>'
                       + review_keys_summary(keys, reviews, today, closed=True) + '</span></template>')
    return ''.join(updates)


def review_version(item: list_records.ListItem) -> str:
    key = item.report.evidence_key if isinstance(item.report, list_records.ListReport) else ''
    version: tuple[object, ...] = (str(item.updated), len(item.log), item.reviews, key)
    if item.later_reports:
        # Keep the report words out of the page data.
        history = json.dumps([asdict(report) for report in item.later_reports])
        version += (hashlib.sha256(history.encode()).hexdigest(),)
    return html.escape(json.dumps(version), quote=True)


def waiting_feedback_form(entry: ListRecord, secret: str, parking_label: str, members: staff.StaffSnapshot, *, unread: bool,
                          mark: TopPriorityMark, menu: str, change_read: str = '') -> str:
    top = top_button(mark)
    work = work_buttons(entry)
    setting = mockup_setting(entry)
    unpause = unpause_button(entry.item)
    repair = (repair_buttons(entry, members, repaired=False)
              if isinstance(list_records.ask_report(entry.item), list_records.ListReport) else '')
    close = (CLOSE_ITEM_BUTTON if entry.item.state is not list_records.ItemState.CLOSED
             and the_list.is_refusal_question(entry.item) else '')
    if not work and not setting and not parking_label and not unread and not top and not repair and not unpause and not close and not menu:
        return ""
    parked = '' if parking_label else ' hidden'
    unpark = parked if entry.item.state != list_records.ItemState.CLOSED else ' hidden'
    key = html.escape(entry.key.replace('/', '-'), quote=True)
    note = 'Parked until ' + parking_label if parking_label else ''
    read = mark_read_button(suggested_action(entry.item.state, works_shown=False, unread=unread)) if unread else ''
    closed = ' data-closed-actions' if entry.item.state is list_records.ItemState.CLOSED else ''
    return (FEEDBACK_FORM + f' data-waiting-actions{closed}>' + signed_form_fields(entry, secret, change_read=change_read)
            + '<input type="hidden" name="words"><input type="hidden" name="until">'
            + f'<p data-parked-detail{parked}>{note}</p>'
            + setting + '<div class="list-actions">' + work + close + read + top + unpause + menu
            + '<div class="list-parking-actions">'
            + f'<button name="action" value="unpark" id="unpark-{key}"{unpark}>Unpark</button></div></div>'
            + repair + '<span role="status" data-send-status hidden></span></form>')


def tag_label(value: str) -> str:
    return "#" + value


def value_pill(value: str, label: str) -> str:
    return (f'<span data-value-pill="{html.escape(value, quote=True)}"><span>{html.escape(label)}</span>'
            f'<button type="button" aria-label="Remove {html.escape(label, quote=True)}">×</button></span>')


def value_picker(pills: str = "", *, field_id: str = "", label: str = "", placeholder: str = "",
                 remove_only: bool = False) -> str:
    identity = f' id="{html.escape(field_id, quote=True)}"' if field_id else ""
    field = "" if remove_only else (
        f'<input type="text"{identity}'
        f' aria-label="{html.escape(label, quote=True)}" placeholder="{html.escape(placeholder, quote=True)}"'
        ' role="combobox" aria-autocomplete="list" aria-expanded="false" autocomplete="off">'
        '<div data-value-choices role="listbox" popover="manual"></div>')
    return f'<div class="list-value-picker"><span data-value-pills>{pills}</span>{field}</div>'


TAG_EDIT_STATUS = ('<p data-tag-pending role="status" hidden></p>'
                   '<p data-tag-error role="status" hidden></p>')


def row_tags(tags: Iterable[str]) -> str:
    pills = ''.join(value_pill(tag, tag_label(tag)) for tag in tags)
    return '<div data-tag-editor>' + value_picker(pills, remove_only=True) + TAG_EDIT_STATUS + '</div>'


def filter_line(owners: list[record_table.Chip], owner_selected: str, tags: tuple[str, ...]) -> str:
    owner = next((chip for chip in owners if chip.value == owner_selected), owners[0])
    owner_pill = "" if owner.value == "all" else value_pill(owner.value, html.unescape(owner.label_html))
    tag_pills = ''.join(value_pill(tag, tag_label(tag)) for tag in tags)
    return ('<div class="record-filter-row list-filter-line"><span aria-hidden="true">Filter</span>'
            + '<div role="group" aria-label="Filter">'
            + '<div data-picker="owner"><label for="list-owner-type">Owner</label>'
            + value_picker(owner_pill, field_id="list-owner-type", label="Filter by owner", placeholder="All") + '</div>'
            + '<div data-picker="tag"><label for="list-tag-search">Tag</label>'
            + value_picker(tag_pills, field_id="list-tag-search", label="Filter by tags", placeholder="Add tag")
            + '<span id="list-tag" hidden><button type="button" data-tag-chip></button></span></div>'
            + '<div hidden>' + record_table.chip_row('Owner', owners, owner_selected, encode_values=True)
            + '</div></div></div>')


def unread_reply_block(entry: ListRecord, replies: UnreadItemReplies, cards: list[QuestionCard],
                       today: datetime, answer_links: AnswerLinks, names: staff_names.StaffNames) -> str:
    """Show the replies that the Mark read form identifies."""
    list_replies = (panel_questions(entry, entry.item.questions, today, replies.list_ids, names,
                                    answer_links=answer_links, unread_only=True)
                    + ''.join(card.markup for card in cards if card.unread))
    sections: dict[str, tuple[str, list[str]]] = {}
    for reply in replies.linked:
        change, answer = reply.change, reply.answer
        heading = f'Replies from {html.escape(change.id)} · {html.escape(change.title)}'
        _, answers = sections.setdefault(change.key, (heading, []))
        answers.append(time_html(answer.time, today)
                       + answer_html(answer.words.removeprefix('Answer: '), answer_links))
    linked_replies = ''.join(f'<section class="page-question" data-change-replies="{html.escape(key, quote=True)}">'
                             + f'<h3>{heading}</h3>' + ''.join(answers) + '</section>'
                             for key, (heading, answers) in sections.items())
    return '<div data-unread-replies>' + list_replies + linked_replies + '</div>'


def plan_item_cells(row: the_list.ListProjection, today: datetime, members: staff.StaffSnapshot,
                    definition: workflow.Definition) -> str:
    item = row.studio.display
    reply = item_reply(item, parked=plan_panel.parked(item, row.studio.facts, today), unread_reply=row.summary.has_unread_reply,
                       open_question=the_list.has_open_question(item),
                       open_ask=bool(the_list.needs_me_asks(item, members)),
                       agent_question=the_list.question_needs_nate(item), open_followup=row.studio.facts["followup"])
    badge = item_state_badges(item, reply.state_pill, show_saved_answer=False, definition=definition)
    return plan_panel.cells(row.summary, badge, item_links.item_target(row.summary.keeper, row.summary).fragment())


def waits_for_nate(item: list_records.ListItem) -> bool:
    return (the_list.question_item(item) is list_records.QuestionItemKind.TO_NATE
            and list_records.ItemMark.NEEDS_ME in item.marks)


def has_words_field(item: list_records.ListItem, replies: UnreadItemReplies) -> bool:
    """Say if the card of this item has a field for nate's words."""
    if item.state is list_records.ItemState.CLOSED:
        return False
    return not waits_for_nate(item) or the_list.question_can_ask_followup(
        item, replies.list_ids, shown_linked_answer=bool(replies.linked))


def details(entry: ListRecord, today: datetime, secret: str, reviews: ReviewDisplay,
            names: staff_names.StaffNames, visibility: list_question_delivery.WaitingForAnswer | list_question_delivery.QuestionAttention,
            replies: UnreadItemReplies, *, parking_label: str, schedule: DisplayedSchedule, mark: TopPriorityMark,
            progress: ListProgress, routing: the_list.ListQuestionRouting,
            pictures: PictureLinkStore | ListPictureLinks = ListPictureLinks.ADDRESSES_ONLY, linked_items: str = "", changes_html: str = '',
            change_keys: frozenset[str] = NO_CHANGE_KEYS, links: ListLinks | None = None,
            definition: workflow.Definition, plan: plan_panel.PlanDetail | plan_panel.NoPanel = plan_panel.NoPanel.ABSENT) -> str:
    item = entry.item
    links = ListLinks.loaded(entry.keeper) if links is None else links
    if item.state is list_records.ItemState.CLOSED:
        return closed_detail(entry, today, secret, names, progress, replies, visibility=visibility,
                             pictures=pictures, linked_items=linked_items,
                             reviews={} if reviews is LinkedReviewRead.AFTER_RENDER else reviews, links=links,
                             changes_html=changes_html, change_keys=change_keys, definition=definition)
    approval_buttons = approval_status = ""
    panel = ""
    if isinstance(plan, plan_panel.PlanDetail):
        def result_time(moment: datetime) -> str:
            local = moment.astimezone(today.tzinfo)
            if local.date() == today.date():
                return local.strftime("%H:%M %Z")
            return short_list_time(local, today.tzinfo)

        approval_buttons = plan_panel.buttons(entry.keeper, item, definition, plan)
        approval_status = plan_panel.running(plan.press, definition)
        panel = plan_panel.box(plan, lambda row: plan_item_cells(row, today, names.members, definition),
                               definition, result_time)
    waiting, reasons = answer_line_shown(item, visibility), new_item_reasons(entry, visibility, names.members)
    answer_links = AnswerLinks(entry.keeper, links, item.number)
    sections = (review_links(item, reviews, today, answer_links, change_keys=change_keys, reasons=reasons)
                + waiting_note(entry, names, hidden=not waiting))
    failed = visibility.failed if isinstance(visibility, list_question_delivery.QuestionAttention) else NO_FAILED_QUESTIONS
    questions = latest_answer = ''
    if isinstance(schedule, list_records.NoSchedule):
        newest = max(((datetime.fromisoformat(question.answer.answered_at).astimezone(UTC), question)
                      for question in reversed(item.questions) if question.answer is not None),
                     key=lambda answer: answer[0], default=None)
        lead_question = newest[1] if newest is not None and newest[1].question_id not in replies.list_ids else None
        if lead_question is not None:
            latest_answer = question_panel_card(entry, lead_question, today, names, answer_links,
                                                show_question=item.question_kind is not list_records.NoQuestionItem.ORDINARY)
        questions = panel_questions(entry, (question for question in the_list.active_questions(item) if question is not lead_question),
                                    today, replies.list_ids, names, failed, answer_links=answer_links,
                                    show_unread=False, show_pending=item.question_kind is not list_records.QuestionItemKind.TO_NATE)
    if waiting:
        questions = '<div data-waiting-questions>' + questions + '</div>'
    change_read = replies.read_data()
    if not has_words_field(item, replies):
        can_read = the_list.question_can_mark_read(item, replies.list_ids, shown_linked_answer=bool(replies.linked))
        form = waiting_feedback_form(entry, secret, "", names.members, unread=can_read,
                                     mark=TopPriorityMark.HIDDEN, change_read=change_read,
                                     menu=work_item_menu(entry, names.members, definition=definition))
    else:
        form = feedback_form(entry, secret, members=names.members, parking_label=parking_label, schedule=schedule,
                             today=today, mark=mark, routing=routing, unread_answers=replies.list_ids, change_read=change_read,
                             definition=definition, approval_buttons=approval_buttons, approval_status=approval_status)
    return detail_panel(
        entry, sections + questions + form + saved_words_retry_source(entry, secret), today, names, replies, progress,
        ask_boxes(entry, secret, names, answer_links, change_read), latest_answer=latest_answer, schedule=schedule,
        linked_items=linked_items, changes_html=changes_html,
        change_keys=change_keys, description=description_section(entry, secret, links, names) + panel, links=links,
        pictures=PictureLinkAccess(pictures, secret) if isinstance(pictures, PictureLinkStore) else pictures,
        failed_questions=failed, report_evidence=report_evidence(item, reviews),
        plan_shown=isinstance(plan, plan_panel.PlanDetail), reasons=reasons, definition=definition)


HANA_HISTORY = re.compile(r"hana/[AD][1-9]\d*")


def imported_change_key(key: str) -> tuple[str, str] | None:
    # The first Hana review table used A and D numbers.
    if HANA_HISTORY.fullmatch(key):
        return "hana", key.split("/")[1]
    return change_review.split_row_key(key)


def imported_owner_name(members: staff.StaffSnapshot, keys: Sequence[str]) -> str:
    pair = imported_change_key(keys[0]) if keys else None
    return members.page_name(pair[0]) if pair else staff.NAME_UNAVAILABLE


def imported_change(key: str) -> dict[str, str]:
    """Read the exact Reviewed row without assigning a new review owner."""
    pair = imported_change_key(key)
    if not pair:
        return {}
    owner, identity = pair
    path = change_review.lists_directory() / f"{change_review.PREFIX}{owner}.md"
    if path.is_file() and not path.is_symlink():
        snapshot = change_review.review_snapshot(path, selected_rows=frozenset({identity}))
        for row in snapshot.reviewed:
            if row["#"] == identity:
                return row
    return {}


def imported_proposal(key: str) -> str:
    path = Path(key.removeprefix("proposal/"))
    if (path.parent == Path.home() / "rust/hanadocs/issues" and path.suffix == ".md"
            and not path.is_symlink() and path.is_file()):
        return path.read_text()
    return ""


def history_text(value: str) -> str:
    return re.sub(r"<!--.*?-->", "", value, flags=re.DOTALL).strip()


def imported_investigation(key: str) -> Iterable[investigation.Investigation]:
    if re.fullmatch(r"investigation/[A-Za-z0-9_-]+/I[1-9]\d*", key):
        try:
            yield investigation.list_evidence_record(key)
        except (OSError, list_destination.InvestigationError):
            return


def import_details(number: int, keys: Sequence[str]) -> str:
    """Show historical text without offering review actions."""
    sections: list[str] = []
    for key in keys:
        if key.startswith("investigation/"):
            for report in imported_investigation(key):
                sections.extend(investigation_text(report))
            continue
        if key.startswith("proposal/"):
            text = imported_proposal(key)
            if not text:
                continue
            header = issues.issue_text_header(text)
            issue = issues.Issue(Path(key.removeprefix("proposal/")), header.decoded_fields())
            body = text[len(header.opening) + sum(map(len, header.lines)) + len(header.closing):].strip()
            fields = (("Proposal", body), ("Decision", issue.value("reason")), ("Date", issue.value("date_closed")))
        else:
            row = imported_change(key)
            if not row:
                continue
            fields = tuple((label, row.get(column, "")) for label, column in (
                ("Description", "Change"), ("How to try", "How to check"), ("Verdict", "Verdict"), ("Decision date", "Date")))
        words = "".join(f"<h4>{label}</h4>" + item_text_html(value, paragraphs=True)
                        for label, raw in fields
                        if (value := history_text(raw)))
        if words:
            sections.append(words)
    if not sections:
        return ""
    return f'<section class="list-field-history"><h3>List {number}</h3>{"".join(sections)}</section>'


def import_verdict(keys: Sequence[str]) -> str:
    if not keys:
        return ""
    key = keys[0]
    if key.startswith("proposal/"):
        text = imported_proposal(key)
        if not text:
            return ""
        fields = issues.issue_text_header(text).decoded_fields()
        verdict = issues.Issue(Path(key), fields).value("reason")
    else:
        row = imported_change(key)
        verdict = row.get("Verdict", "")
    return f"<small>{html.escape(verdict)}</small>" if verdict else ""


def closed_detail(entry: ListRecord, today: datetime, secret: str, names: staff_names.StaffNames,
                  progress: ListProgress, replies: UnreadItemReplies, *,
                  visibility: list_question_delivery.WaitingForAnswer | list_question_delivery.QuestionAttention,
                  reviews: ReviewRecords, pictures: PictureLinkStore | ListPictureLinks = ListPictureLinks.ADDRESSES_ONLY,
                  changes_html: str = '', change_keys: frozenset[str] = NO_CHANGE_KEYS, linked_items: str = "",
                  links: ListLinks | None = None, definition: workflow.Definition) -> str:
    item = entry.item
    links = ListLinks.loaded(entry.keeper) if links is None else links
    reports: list[investigation.Investigation] = []
    history = ""
    if the_list.closed_import(item):
        for key in linked_review_keys(item):
            reports.extend(imported_investigation(key))
        history = import_details(item.number, [key for key in item.reviews if not key.startswith("investigation/")])
        if history or reports:
            changes_html = history
    else:
        for key in linked_review_keys(item):
            if (review := reviews.get(key)) and isinstance(review.source, review_items.InvestigationSource):
                reports.append(review.source.record)
    answer_links = AnswerLinks(entry.keeper, links, item.number)
    sections = "".join(linked_html(text, answer_links) for text in _report_review_details(item, reviews))
    sections += closed_note(item, names, today.tzinfo, unread=bool(replies))
    menu = work_item_menu(entry, names.members, definition=definition)
    if replies or the_list.has_open_question(item):
        failed = visibility.failed if isinstance(visibility, list_question_delivery.QuestionAttention) else NO_FAILED_QUESTIONS
        sections += panel_questions(entry, the_list.active_questions(item), today, replies.list_ids, names, failed,
                                    answer_links=answer_links, show_unread=False)
    if replies or menu:
        sections += waiting_feedback_form(entry, secret, "", names.members, unread=bool(replies),
                                          mark=TopPriorityMark.HIDDEN, menu=menu, change_read=replies.read_data())
    sections += saved_words_retry_source(entry, secret)
    return detail_panel(entry, sections, today, names, replies, progress, linked_items=linked_items,
                        changes_html=changes_html, change_keys=change_keys, links=links,
                        description="" if (history or reports and the_list.closed_import(item)) and not item.description
                        else description_section(entry, secret, links, names),
                        pictures=PictureLinkAccess(pictures, secret) if isinstance(pictures, PictureLinkStore) else pictures,
                        report_evidence=report_evidence(item, reviews), investigations=tuple(reports), definition=definition)


@conf.one_read_per_file()
def render_item_detail(root: Path, entry: ListRecord, *, status: change_page.DeliveryStatus,
                       review_records: ImmediateReviewRecords, held_unlinks: HeldSequenceUnlinks | None = None) -> bytes:
    """Render the detail for a single List record. Read only the List items that hold its changes."""
    with change_store.named((*entry.item.reviews, *review_page.review_detail_keys(entry.item))):
        return _render_item_detail(root, entry, status, review_records, held_unlinks)


def _render_item_detail(root: Path, entry: ListRecord, status: change_page.DeliveryStatus,
                        review_records: ImmediateReviewRecords, held_unlinks: HeldSequenceUnlinks | None) -> bytes:
    definition = workflow.read()
    item = entry.item
    today = the_list.now().astimezone(user_zone())
    names = staff_names.StaffNames(staff.snapshot())
    imported = the_list.closed_import(item)
    item_details.end_step("names")
    changes = (ItemChangesSection() if imported else item_changes(
        entry, review_page.read_linked_changes(root, set(item.reviews), names.members, zone=user_zone())))
    replies = unread_item_replies(item, changes)
    item_details.end_step("changes")
    reviews: ReviewRecords = {}
    if not imported and review_detail_keys(item, change_keys=changes.keys):
        # Only matching records need handoff checks. Keep the published copies when available.
        selected = review_page.resolve_list_reviews(
            {} if review_records is LinkedReviewRead.FROM_DISK else review_records,
            review_page.ListReviewKeys.for_items((item,)), members=names.members,
            mode=review_page.ListReviewReadMode.FILL_MISSING,
            read=lambda keys: read_opened_reviews(root, names.members, keys,
                                                  (list_records.ScannedListRow(entry.keeper, item),)))
        reviews = {review_page.review_key(key): value for key, value in selected.items()}
    item_details.end_step("reviews")
    visibility = item_visibility(entry, status)
    item_details.end_step("question")
    schedule = schedule_display(item)
    parked = the_list.parking_active(item.parked_until, today)
    settings = conf.read("review_links")
    routing = list_routing(names.members, settings)
    secret = form_secret(root)
    folder = record_store.live_list_folder(list_records.list_folder_identity(entry.keeper))
    held = () if held_unlinks is None else held_unlinks.get(folder, ())
    item_details.end_step("settings")
    links = ListLinks.loaded(entry.keeper, held_unlinks=held)
    item_details.end_step("links")
    model = list_settings.read_model(list_records.folder(entry.keeper))
    plan = plan_panel.load(entry.keeper, item, model)
    if isinstance(plan, plan_panel.PlanDetail):
        entry = ListRecord(entry.keeper, plan.view.shown(item))
    pictures = PictureLinkStore(root)
    item_details.end_step("plan")
    with new_item_dialog.saved_submission_settings(settings):
        progress = item_progress(item, names, schedule)
        item_details.end_step("progress")
        linked_items = sequence_html(entry, links.group(item, today, model=model), names.members, secret,
                                     model=model, definition=definition)
        item_details.end_step("sequence")
        # List 2929: a Closed item shows its changes too; most old finished items are Closed.
        changes_html = render_item_changes(item, changes, change_card_browser(root) if changes.items else None,
                                           frozenset(reply.change.key for reply in replies.linked), names.members,
                                           definition=definition)
        item_details.end_step("change rows")
        body = details(entry, today, secret, reviews, names, visibility, replies, plan=plan,
                       parking_label=field_html("parked_until", item.parked_until, today, names, definition=definition) if parked else "",
                       schedule=schedule, mark=top_priority_mark(TopPriority.SHOWN, names.members, item),
                       progress=progress, routing=routing, pictures=pictures, linked_items=linked_items, links=links,
                       changes_html=changes_html, change_keys=changes.keys, definition=definition)
    item_details.end_step("text")
    # A fragment can name a Closed item that the initial page omitted.
    row = ""
    if item.state is list_records.ItemState.CLOSED:
        facts, _ = project_studio_row(entry.keeper, item, detail_revision(item, body, secret))
        markup = linked_closed_row(entry, 0, model=model, names=names, today=today, secret=secret,
                                   owner_display=owner_displays(names, {entry.key: facts}), links=links,
                                   pictures=pictures, facts=facts, definition=definition,
                                   reviews=reviews, change_keys=changes.keys)
        row = f'<template data-linked-row><table>{markup}</table></template>'
        # A closed card needs live controls only when the browser still has a draft.
        if not imported:
            composer = feedback_form(entry, secret, members=names.members, parking_label="", schedule=schedule,
                                     today=today, routing=routing, unread_answers=replies.list_ids, definition=definition)
            links_html = review_links(item, reviews, today, AnswerLinks(entry.keeper, links, item.number), change_keys=changes.keys)
            body += f'<template data-draft-controls>{links_html}{composer}</template>'
    return page_frame.complete_detail(f'<div data-list-card-detail>{body}</div>{row}'.encode())


def request_search_words(item: list_records.ListItem) -> str:
    """Read the request words that the text search matches, without pasted file paths."""
    return item_links.PASTED_PATH.sub(" ", the_list.added_words(item))


def description_body_html(item: list_records.ListItem, links: AnswerLinks) -> str:
    text = the_list.item_description(item)
    return (question_text_html(text, links, paragraphs=True) if text
            else '<span class="description-empty">No description yet.</span>')


def description_section(entry: ListRecord, secret: str, links: ListLinks, names: staff_names.StaffNames) -> str:
    """Show the description of the ask; an open item also carries the signed editor."""
    item = entry.item
    before = html.escape(the_list.item_description(item), quote=True)
    heading = "Description"
    if not item.description:
        heading = change_page.filing_words_heading(heading, the_list.item_filing(item), names)
    editor = button = ''
    if secret and item.state is not list_records.ItemState.CLOSED:
        request = form_nonce.take()
        token = signed_token(secret, entry.keeper, item.id, request)
        button = ('<button type="button" data-edit-description aria-label="Edit description"'
                  f' title="Edit description">{page_frame.EDIT_PENCIL}</button>')
        editor = (f'<form data-description-editor data-request="{html.escape(request, quote=True)}" data-token="{token}"'
                  ' novalidate hidden><textarea name="description" rows="6" aria-label="Item description" required>'
                  '</textarea><div><button type="submit">Save</button>'
                  '<button type="button" data-cancel-description>Cancel</button></div></form>'
                  '<p data-description-error role="status" hidden></p>'
                  '<p data-description-held hidden></p>')
    description = description_body_html(item, AnswerLinks(entry.keeper, links, item.number))
    return (f'<section class="list-field-description" data-description="{before}"><h3>{heading}{button}</h3>'
            f'<div class="description-box" data-description-text>{description}</div>{editor}</section>')


TITLE_EDITOR_TEMPLATE = (
    '<template data-list-title-template><div data-title-controls>'
    '<span data-title-line><button type="button" data-edit-title'
    f' aria-label="Edit title" title="Edit title">{page_frame.EDIT_PENCIL}</button></span>'
    '<form data-title-editor novalidate hidden><input type="text" name="title" aria-label="Item title" required>'
    '<button type="submit">Save</button><button type="button" data-cancel-title>Cancel</button></form>'
    '<p data-title-error role="status" hidden></p></div></template>'
)

VALUE_PICKER_TEMPLATE = '<template id="list-value-picker">' + value_picker() + value_pill("", "") + '</template>'
OPEN_TAG_EDITOR_TEMPLATE = '<template id="list-open-tag-editor"><div data-open-tag-editor>' + TAG_EDIT_STATUS + '</div></template>'


def answer_failures(root: Path, ids: Iterable[str], members: staff.StaffSnapshot,
                    stamps: dict[Path, record_store.FileStamp] | None) -> dict[str, str]:
    """Return the current notice for each saved answer."""
    messages: dict[str, str] = {}
    for identity in ids:
        try:
            if stamps is not None:
                path = root / go_ledger.LEDGER_FOLDER / f"{identity}.json"
                stamps[path] = record_store.file_stamp(path)
            entry = go_ledger.read(root, identity)
        except (OSError, ValueError):
            continue
        missing = reported_recipients(entry, members)
        messages[entry["ask"]] = (f'{entry["what"]} Not sent to {missing}.' if missing else
                                  NO_DELIVERY_UNCONFIRMED if go_ledger.is_unsent(entry) and not go_ledger.sending(entry) else "")
    return messages


def prose_links_version(targets: tuple[object, ...], inline: tuple[object, ...], facts: the_list.StudioRowFacts) -> str:
    """Name the links in the texts of a card. An open card shows its new detail when this name changes.
    A row that waits for the index repair can miss a link, so the repair changes the name."""
    links = (targets, inline, "waits for repair") if facts.get("waits_for_repair") else (targets, inline)
    return hashlib.sha256(repr(links).encode()).hexdigest()[:24] if any(links) else ""


def item_rows(entry: ListRecord, names: staff_names.StaffNames, today: datetime, index: int, secret: str,
              reviews: ReviewDisplay, *, model: list_settings.Model, pictures: PictureLinkStore,
              step: list_records.WorkStep | list_records.NoStep,
              plan: plan_panel.PlanView | plan_panel.NoPanel = plan_panel.NoPanel.ABSENT,
              document_version: tuple[int, ...] = (),
              owner_cell: str, owner_sort: str, search_text: SearchText, parked: bool,
              open_question: bool, open_followup: bool, open_ask: bool, needs_me: bool, asked_after_park: bool = False,
              agent_question: bool = False, source_stamps: dict[Path, record_store.FileStamp] | None = None,
              visibility: list_question_delivery.WaitingForAnswer | list_question_delivery.QuestionAttention,
              replies: UnreadItemReplies, schedule: DisplayedSchedule, mark: TopPriorityMark,
              hidden: bool = False, links: ListLinks,
              change_keys: frozenset[str] = NO_CHANGE_KEYS,
              change_versions: tuple[tuple[review_items.ReviewItem, change_page.LinkedChange], ...] = (),
              inline_targets: tuple[item_links.ItemLinkTarget | str, ...] = (),
              reply: ListReply, unparked_reply: ListReply, facts: the_list.StudioRowFacts, late_reason: str = "",
              definition: workflow.Definition,
              queued: owner_work.QueuedWork | owner_work.NoWork = owner_work.NoWork.NOT_IN_WORK) -> str:
    item = entry.item
    pill = reply.state_pill
    producer = owner_name(names.members, item.producer)
    unread_at = list_records.time_value(facts["unread_at"])
    unread = isinstance(unread_at, datetime)
    waiting = isinstance(visibility, list_question_delivery.WaitingForAnswer)
    progress = ListProgress("", list_records.NoTimestamp.UNSET, displayed_work(item, schedule)[1], "")
    if facts["repair_step"]:
        producer_html = names.html(item.producer, producer)
        progress = progress._replace(next_step=producer + " repairs it again", repair_producer_html=producer_html)
    scheduled = not isinstance(schedule, list_records.NoSchedule)
    eta, _ = displayed_work(item, schedule)
    due = the_list.eta_due(eta)
    timed = isinstance(plan, plan_panel.NoPanel) and shows_eta(item, eta, scheduled=scheduled)
    eta_sort = eta_sort_value(eta, today, timed=timed)
    change_unread = replies.change_time
    values: tuple[object, ...] = (item.number, owner_sort, producer.casefold(), eta_sort, item.title.casefold(),
              shown_state(item, pill).casefold(), progress.next_step.casefold(),
              max(unread_at.timestamp() if unread else 0, change_unread.timestamp() if change_unread else 0))
    rank = queued.place if isinstance(queued, owner_work.QueuedWork) and isinstance(queued.place, int) else None
    if model is list_settings.Model.NEW:
        values += ((rank, owner_sort) if rank is not None else None,)
    parking = (list_records.ParkUntilDelivered.DELIVERED.value
               if item.parked_until is list_records.ParkUntilDelivered.DELIVERED else str(parked).lower())
    key = entry.key
    attributes = {
        "key": key, "number": str(item.number), "owner": str(item.owner), "producer": item.producer,
        "item-type": type_value(list_records.item_type(item)),
        "state": item.state.value, "marks": json.dumps(list_records.ordered_marks(item.marks)),
        "needs-me": str(needs_me).lower(),
        "unpark-needs-me": str(the_list.needs_nate(item, names.members, parked=False, asked_after_park=False)
                               if parked else needs_me).lower(),
        "unread": str(unread).lower(), "parked": parking, "waiting-for-answer": str(waiting).lower(),
        "open-question": str(open_question).lower(), "reply-chip": reply.chip.value, "reply-pill": pill or "",
        "unpark-reply-chip": unparked_reply.chip.value, "unpark-reply-pill": unparked_reply.state_pill or "",
        "unread-delivery": str(facts["unread_delivery"]).lower(),
        "unread-answer": str(bool(replies.list_ids)).lower(),
        "title": search_text.title, "owner-name": search_text.owner,
        "order": str(index), "sort-values": json.dumps(values, ensure_ascii=False),
    }
    if sources := investigation_search(item, names.members):
        attributes["investigations"] = sources
    if ids := facts["answer_deliveries"]:
        attributes["answer-failures"] = json.dumps(answer_failures(pictures.root, ids, names.members, source_stamps))
    if conversation_membership(item) is not None:
        attributes["conversation-chip"] = reply.chip.value
    if item.conversation is not None:
        attributes["has-conversation"] = "true"
    if isinstance(plan, plan_panel.NoPanel) and (delivery := delivered_key(key, item.state, facts["state_entered"])):
        attributes["delivery-key"] = delivery
    for name, active in (
        ("keeper-produces", item.producer == entry.keeper), ("open-followup", open_followup),
        ("asked-after-park", asked_after_park), ("open-ask", open_ask), ("agent-question", agent_question),
        ("work-question", has_work_question(entry)),
    ):
        if active:
            attributes[name] = "true"
    if search_text.request:
        attributes["request-words"] = search_text.request
    if item.state is not list_records.ItemState.CLOSED:
        change_read = replies.read_data()
        title_request = ListFormRequestPrefix(form_nonce.take(), the_list.published_unread_update(facts),
                                              shown_replies=shown_replies_digest(change_read)).format()
        attributes["title-request"] = title_request
        attributes["title-token"] = signed_token(secret, entry.keeper, item.id, title_request)
        if change_read:
            attributes["change-read"] = change_read
    if change_unread is not None:
        attributes["unread-change"] = "true"
        attributes["change-answer-time"] = str(change_unread.timestamp())
    if isinstance(report := list_records.ask_report(item), list_records.ListReport):
        attributes["report"] = report.kind.value
    if isinstance(question_kind := the_list.question_item(item), list_records.QuestionItemKind):
        attributes["question-item"] = question_kind.value
        attributes["question-update"] = the_list.question_row_revision(facts["question_updates"], change_keys)
        attributes["question-read-updates"] = json.dumps(facts["question_read_updates"])
    keys = linked_review_keys(item)
    if keys:
        attributes["list-review-keys"] = json.dumps(keys, ensure_ascii=False)
    detail_keys = review_detail_keys(item, change_keys=change_keys, original_question=facts["question_review_key"])
    shows_reviews = (any(identity not in change_keys for identity in keys)
                     and not (item.state is list_records.ItemState.CLOSED
                              and the_list.projected_import(entry.keeper, item.id, facts)))
    if item.state is list_records.ItemState.CLOSED:
        if shows_reviews:
            attributes["closed-review-version"] = facts["review_version"]
    elif reviews is LinkedReviewRead.AFTER_RENDER and detail_keys:
        attributes["list-review-version"] = facts["review_version"]
    if item.tags:
        attributes["tags"] = json.dumps([tag.text for tag in item.tags], ensure_ascii=False)
    row_id = key.replace("/", "-")
    panel = f"list-detail-{row_id}"
    created = item_created_text(item.opened, today.tzinfo)
    number = page_frame.list_row_toggle(str(item.number), f"Show item {item.number}",
                                        aria_controls=panel, id=f"list-toggle-{row_id}",
                                        **({"aria_description": created} if created else {}))
    row_id = html.escape(row_id)
    title = type_icon(list_records.item_type(item), model=model, definition=definition) + '<strong>' + html.escape(item.title) + '</strong>'
    if mark is TopPriorityMark.TOP_ITEM:
        title = TOP_ITEM_MARK + title
    question_late = the_list.question_late(item, entry.keeper)
    word = step_word(step, definition) if model is list_settings.Model.NEW else ""
    if word:
        attributes["step"] = word
    state = item_state_badges(item, pill, show_saved_answer=False, question_late=question_late,
                              step=word, definition=definition)
    if isinstance(plan, plan_panel.PlanView) and plan.text:
        state += f'<small data-plan-count>{plan.text}</small>'
    waits = waits_html(item, links, model, queued)
    state += waits
    if late_reason:
        attributes["late-reason"] = late_reason
        state += f'<small class="warning" data-late-reason>{html.escape(late_reason)}</small>'
    if shows_new_answer(item, reply, replies):
        state += new_answer_html(definition)
    if pill is None or state_pill_hidden(item):
        state += state_note_html(item)
    if isinstance(item.report, list_records.ListReport) and facts["state_entered"]:
        entered = datetime.fromisoformat(facts["state_entered"])
        if item.state is list_records.ItemState.CLOSED:
            entered = max(replies.answer_times(), default=entered)
        state += '<small data-list-state-time>Since ' + time_html(entered, today) + '</small>'
    question_note = question_answering_note(entry, names, followup=open_followup) if open_question else ""
    state += question_note
    if not facts.get("choice_failures"):
        state += words_note(entry, names, today)
    state += check_row_html(item, today, parked=parked or scheduled)
    if scheduled:
        state += '<small data-scheduled-note>' + html.escape(schedule_label(schedule, today)) + '</small>'
        if facts["follow_scheduled"] and item.start_delay_hours:
            state += (f'<small data-start-delay-note>{delay_words(item.start_delay_hours)} after'
                      + f' {item_names(the_list.after_numbers(item))}</small>')
    parking_label = field_html("parked_until", item.parked_until, today, names, definition=definition) if parked else ""
    if parking_label:
        state += '<small data-parked-note>Parked until ' + parking_label + '</small>'
    if item.state is list_records.ItemState.CLOSED and the_list.projected_import(entry.keeper, item.id, facts):
        state += import_verdict(item.reviews)
    elif shows_reviews:
        if reviews is LinkedReviewRead.AFTER_RENDER:
            state += CHECKING_REVIEWS
        else:
            state += ('<small data-list-review-summary>'
                      + review_summary(item, reviews, today, change_keys=change_keys) + '</small>')
    state += choice_failure_line(facts.get("choice_failures", ()), names, facts.get("choice_names", {}))
    state += feedback_notice_html(facts["feedback"], names, today)
    overdue = timed and not scheduled and due is not None and due < today
    eta_class = "list-eta warning" if overdue else "list-eta"
    full_eta = html.escape(eta_text(eta, today)) if timed else "—"
    short_eta = eta_cell_text(eta, today) if timed else "—"
    eta_cell = (f'<span class="{eta_class}" id="list-eta-{row_id}" tabindex="0" title="{full_eta}">'
                + f'<span class="list-eta-text">{eta_lines_html(short_eta)}</span>'
                + f'<span class="list-eta-full" aria-hidden="true">{full_eta}</span></span>')
    answer_links = AnswerLinks(entry.keeper, links, item.number)
    cells = (number, owner_cell, field_html("producer", item.producer, today, names, definition=definition), eta_cell,
             title + row_tags(tag.text for tag in item.tags), state, progress.next_step_cell(item, lambda: answer_links))
    linked_review_versions = (() if reviews is LinkedReviewRead.AFTER_RENDER
                              else tuple(reviews[key] for key in detail_keys if key in reviews))
    prose_targets = (*item_links.named_targets(answer_links, facts["prose_numbers"], facts["prose_tags"]),
                     *review_answer_targets(entry, reviews, answer_links, change_keys))
    prose_version = prose_links_version(prose_targets, inline_targets, facts)
    sequence = links.sequence_version(item, today, model=model)
    # The Late mark and the agent that answers change with the orders, not with the item. So the card version carries them.
    version_data = (facts["revision"], mark, visibility, parked, sequence, question_late, question_note,
                    linked_review_versions, replies.read_data(), change_versions,
                    picture_versions(pictures, entry.keeper, item.id, facts["picture_urls"]), prose_version)
    if isinstance(plan, plan_panel.PlanView):
        version_data += (plan.items, document_version, today.date())
    if model is list_settings.Model.NEW:
        cells = (*cells[:2], str(rank) if rank is not None else "", *cells[2:])
        version_data = (*version_data, rank, waits)
    version_data += item_details.screenshot_version(item)
    # A new signing key needs fresh forms even when the item stays the same.
    card_version = hmac.new(secret.encode(), repr(version_data).encode(), hashlib.sha256).hexdigest()[:24]
    extra = ""
    if needs_me or attributes["unpark-needs-me"] == "true":
        start, waits, wait_asks = needs_me_items.render(entry.keeper, item, names, today,
            approval=partial(approval_form, entry, secret=secret, change_read=replies.read_data(),
                             update=the_list.published_unread_update(facts)), owner_name=partial(owner_name, names.members),
            text=lambda words: linked_html(item_text_html(words), answer_links))
        attributes["wait-start"] = start
        attributes["wait-asks"] = json.dumps(wait_asks)
        extra = f'<td colspan="{len(cells)}" data-wait-cell>{waits}</td>'
    return list_row_markup(attributes, panel, cells, card_version, prose_version, hidden=hidden, extra=extra,
                           labels=RANK_HEADERS if model is list_settings.Model.NEW else HEADERS,
                           queued_work=isinstance(queued, owner_work.QueuedWork))


def list_row_markup(attributes: Mapping[str, str], panel: str, cells: tuple[str, ...], card_version: str,
                    prose_version: str, *, labels: tuple[str, ...], hidden: bool, extra: str = "",
                    queued_work: bool = False) -> str:
    attrs = ''
    for name, value in attributes.items():
        escaped = (record_table.identity_attribute(value) if name in ("key", "owner", "producer")
                   else html.escape(value, quote=True))
        attrs += f' data-{name}="{escaped}"'
    panel = html.escape(panel)
    marker = ' data-queued-work' if queued_work else ""
    row = ''.join('<td' + (' class="record-id"' if label == '#' else '')
                  + (f' data-list-rank="{cell}"{marker}' if label == "Rank" else '')
                  + f' data-label="{label}">{cell}</td>' for label, cell in zip(labels, cells))
    hidden_attr = ' hidden' if hidden else ''
    return (f'<tbody data-list-item{attrs} data-list-card-version="{card_version}" data-detail-revision="{card_version}"'
            + f' data-list-prose-version="{prose_version}"'
            + f'{hidden_attr}><tr class="list-row">' + row + extra
            + f'</tr><tr data-detail id="{panel}" hidden><td colspan="{len(cells)}"></td></tr></tbody>')


def detail_revision(item: list_records.ListItem, body: str, secret: str) -> str:
    version = re.sub(r'<div data-list-review-links>.*?</div>', '', body, count=1, flags=re.DOTALL)
    # Keep the unread fingerprint in the detail revision.
    version = re.sub(r'(name="request" value="|data-unlink-request="|data-request=")[a-f0-9]{32}', r'\1', version)
    version = re.sub(r'(name="token" value="|data-unlink-token="|data-token=")[a-f0-9]{64}', r'\1', version)
    return hmac.new(secret.encode(), f'list-detail:{item.updated}\0{item.title}\0{version}'.encode(),
                    hashlib.sha256).hexdigest()

@dataclass(frozen=True)
class ListQuestionDelivery:
    delivery: change_page.MessageDelivery
    status: change_page.DeliveryStatus


class UnparkOutcome(Enum):
    """The Unpark result to report on the List page."""

    CLEARED = "cleared"
    CLEARED_NEWER_PARKING_ACTIVE = "cleared_newer_parking_active"
    EXPIRED = list_records.UnparkNoChangeReason.EXPIRED.value
    NO_ACTIVE_PARKING = list_records.UnparkNoChangeReason.NO_ACTIVE_PARKING.value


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


@dataclass(frozen=True)
class PriorityWithStart(PriorityWordsDelivery):
    start_notice: ListFeedbackDelivery


class RefusedPriorityWords(Enum):
    NOT_SAVED = "not_saved"


@dataclass(frozen=True)
class PlanApprovalDelivery:
    notices: tuple[ListFeedbackDelivery, ...]
    pending: bool = False


ListActionSubmission = ListActionNotice | ListActionWithWords | PriorityWordsDelivery | RefusedPriorityWords | PlanApprovalDelivery


class NotFixedReceiptState(StrEnum):
    ABSENT = "absent"
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    REFUSED = "refused"


class NotFixedReceipt(TypedDict):
    request: str
    state: NotFixedReceiptState


# The page sends this action when an action outside the item form read the shown replies.
SHOWN_READ_ACTION = "read-shown"


class ListTagAction(StrEnum):
    ADD = "add-tag"
    REMOVE = "remove-tag"


@dataclass(frozen=True)
class TagRemoval:
    request: str
    tag: list_records.Tag

    def source_prefix(self, source: str = list_records.PAGE_SOURCE) -> str:
        fingerprint = hashlib.sha256(json.dumps((self.request, self.tag.text)).encode()).hexdigest()
        return f"{source} tag removal {fingerprint}."

    def recover_removed_tags(self, item: list_records.ListItem) -> list[str]:
        if self.tag in item.tags:
            return []
        prefixes = tuple(self.source_prefix(source) for source in list_records.PAGE_SOURCES)
        for entry in reversed(item.log):
            if isinstance(entry.what, list_records.TagsChanged):
                if self.tag in entry.what.tags:
                    break
                if entry.source.startswith(prefixes):
                    return [self.tag.text]
        return []


class NoTagRemoval(Enum):
    CHECK_CURRENT_TAGS = "read current tags without checking a removal"



class TaskRowAssignment(TypedDict):
    owner: str
    owner_html: str
    owner_sort: str
    owner_name: str
    producer: str
    producer_html: str
    producer_sort: str


class SavedActionState(TypedDict):
    answer_unread: NotRequired[bool]
    plan_count: NotRequired[str]
    task_assignment: NotRequired[TaskRowAssignment]
    late_reason: str
    step: NotRequired[str]
    unread: str
    unread_sort: float
    item_state: str
    item_marks: NotRequired[str]
    needs_me: NotRequired[str]
    unpark_needs_me: NotRequired[str]
    parked: str
    parked_until: str
    check_html: str
    waiting_for_answer: str
    open_question: str
    question_note_html: NotRequired[str]
    words_note_html: str
    reply_chip: str
    reply_pill: str
    unpark_reply_chip: NotRequired[str]
    unpark_reply_pill: NotRequired[str]
    open_followup: NotRequired[str]
    asked_after_park: NotRequired[str]
    open_ask: str
    agent_question: NotRequired[str]
    work_question: NotRequired[str]
    unread_delivery: NotRequired[str]
    unread_answer: str
    waiting_details_html: NotRequired[str]
    review_summary_html: NotRequired[str]
    park_request_saved: NotRequired[bool]
    not_fixed_receipt: NotRequired[NotFixedReceipt]
    change_answer_time: float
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
    sequence_html: NotRequired[str]
    sequence_state_html: NotRequired[str]
    sequence_key: NotRequired[str]
    linked_items_html: NotRequired[str]
    title: NotRequired[str]
    title_sort: NotRequired[str]
    item_type: NotRequired[str]
    type_icon_html: NotRequired[str]
    description: NotRequired[str]
    description_html: NotRequired[str]
    conversation_chip: NotRequired[str]


def saved_action_state(keeper: str, identity: str, *, status: change_page.DeliveryStatus | None = None,
                       park_request: str = "",
                       not_fixed_request: str = "",
                       review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                       include_detail: bool = False, top_priority: TopPriority = TopPriority.HIDDEN,
                       tag_removal: TagRemoval | NoTagRemoval = NoTagRemoval.CHECK_CURRENT_TAGS) -> SavedActionState:
    owner = staff.StaffId(keeper)
    item = list_records.load(owner, identity)
    saved = action_state(owner, item, status=status, park_request=park_request,
                         not_fixed_request=not_fixed_request, review_records=review_records, include_detail=include_detail, top_priority=top_priority,
                         read_closed_detail=not (park_request or not_fixed_request))
    if include_detail:
        saved.update(title=item.title, title_sort=item.title.casefold())
    saved["tags"] = [tag.text for tag in item.tags]
    if isinstance(tag_removal, TagRemoval):
        saved["removed_tags"] = tag_removal.recover_removed_tags(item)
    return saved


@conf.one_read_per_file()
def action_state(owner: staff.StaffId, item: list_records.ListItem, *,
                 status: change_page.DeliveryStatus | None = None, park_request: str = "",
                 not_fixed_request: str = "",
                 review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                 include_detail: bool = False, top_priority: TopPriority = TopPriority.HIDDEN,
                 include_top_band: bool = False, read_links: Callable[[], ListLinks] | None = None,
                 model: list_settings.Model | Literal["read"] = "read",
                 read_closed_detail: bool = False, definition: workflow.Definition | Literal["read"] = "read") -> SavedActionState:
    if definition == "read":
        definition = workflow.read()
    if model == "read":
        model = list_settings.read_model(list_records.folder(owner))
    if read_links is None:
        read_links = cache(partial(ListLinks.loaded, owner))
    zone = user_zone()
    today = the_list.now()
    local_today = today.astimezone(zone)
    saved_item = item
    plan = plan_panel.load(owner, item, model)
    if isinstance(plan, plan_panel.PlanDetail):
        item = plan.view.shown(item)
    parking = item.parked_until
    parked_until = (parked_label(parking, zone)
                    if parking is not list_records.NoTimestamp.UNSET and the_list.parking_active(parking, today) else "")
    parked = bool(parked_until)
    schedule = schedule_display(item)
    scheduled = not isinstance(schedule, list_records.NoSchedule)
    unread = item.unread_at
    reading = status if status is not None else change_page.DeliveryStatus(review_link.review_root())
    open_question = the_list.has_open_question(item)
    visibility = (list_question_delivery.question_visibility(owner, item, reading) if open_question
                  else list_question_delivery.QuestionAttention())
    waiting = isinstance(visibility, list_question_delivery.WaitingForAnswer)
    members = staff.snapshot()
    entry = ListRecord(owner, item)
    changes = item_changes(entry, review_page.read_linked_changes(reading.root, set(item.reviews), members, zone=zone))
    replies = unread_item_replies(item, changes)
    asked_after_park = parked and the_list.asked_after_park(item)
    open_ask = bool(the_list.needs_me_asks(item, members))
    agent_question = the_list.question_needs_nate(item)
    unread_reply = bool(replies)
    reply = item_reply(item, parked=parked and not asked_after_park, unread_reply=unread_reply,
                       open_question=open_question, open_ask=open_ask, agent_question=agent_question)
    unparked_reply = (item_reply(item, parked=False, unread_reply=unread_reply, open_question=open_question,
                                 open_ask=open_ask, agent_question=agent_question)
                      if parked and not asked_after_park else reply)
    saved: SavedActionState = {"unread": str(isinstance(unread, datetime)).lower(),
                               "unread_sort": unread.timestamp() if isinstance(unread, datetime) else 0,
                               "item_state": item.state.value,
                               "late_reason": "" if isinstance(plan, plan_panel.PlanDetail) else the_list.late_reason(saved_item, local_today, zone=zone, model=model),
                               "item_marks": json.dumps(list_records.ordered_marks(item.marks)),
                               "needs_me": str(the_list.needs_nate(item, members, parked=parked, asked_after_park=asked_after_park)).lower(),
                               "unpark_needs_me": str(the_list.needs_nate(item, members, parked=False, asked_after_park=False)).lower(),
                               "parked": str(parked).lower(), "parked_until": parked_until,
                               "check_html": check_row_html(item, local_today, parked=parked or scheduled),
                               "waiting_for_answer": str(waiting).lower(),
                               "open_question": str(open_question).lower(),
                               "words_note_html": words_note(entry, staff_names.StaffNames(members), local_today),
                               "reply_chip": reply.chip.value, "reply_pill": reply.state_pill or "",
                               "unpark_reply_chip": unparked_reply.chip.value,
                               "unpark_reply_pill": unparked_reply.state_pill or "",
                               "open_followup": str(the_list.has_open_followup(item)).lower(),
                               "asked_after_park": str(asked_after_park).lower(),
                               "open_ask": str(open_ask).lower(),
                               "agent_question": str(agent_question).lower(),
                               "work_question": str(has_work_question(entry, model=model)).lower(),
                               "unread_delivery": str(the_list.unread_delivery(item)).lower(),
                               "unread_answer": str(bool(replies.list_ids)).lower(),
                               "change_answer_time": stamp.timestamp() if (stamp := replies.change_time) else 0}
    if model is list_settings.Model.NEW:
        saved["step"] = step_word(list_records.shown_step(saved_item), definition)
        if list_records.item_type(saved_item) is list_records.ItemType.PLAN:
            saved["plan_count"] = plan.view.text if isinstance(plan, plan_panel.PlanDetail) else ""
    if item.conversation is not None:
        saved["conversation_chip"] = reply.chip.value if conversation_membership(item) is not None else ""
    if open_question and (item.question_kind is list_records.QuestionItemKind.TO_NATE or the_list.has_open_followup(item)):
        saved["question_note_html"] = question_answering_note(entry, staff_names.StaffNames(members))
    if include_detail and item.question_kind is not list_records.NoQuestionItem.ORDINARY:
        saved["sequence_state_html"] = item_state_badges(item, location=ItemBadgeLocation.SEQUENCE, definition=definition)
    if include_top_band:
        saved["top_band_html"] = (
            top_item_band(ListRecord(owner, item), local_today, staff_names.StaffNames(members), links=read_links,
                          definition=definition)
            if top_priority_mark(top_priority, members, item) is TopPriorityMark.TOP_ITEM else "")
    if scheduled:
        saved["scheduled_note"] = schedule_label(schedule, local_today)
    if include_detail:
        eta, _ = displayed_work(saved_item, schedule)
        timed = isinstance(plan, plan_panel.NoPanel) and shows_eta(saved_item, eta, scheduled=scheduled)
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
        if feedback is not None and feedback.action is list_records.ReportVerdict.NOT_FIXED:
            state = (NotFixedReceiptState.DELIVERED if feedback.state == "sent" else NotFixedReceiptState.ACCEPTED)
        saved["not_fixed_receipt"] = NotFixedReceipt(request=request, state=state)
    has_detail = waiting or include_detail and item.state != list_records.ItemState.CLOSED
    if isinstance(item.report, list_records.ListReport):
        saved["state_time_html"] = report_state_time(saved_item, local_today, answers=replies.answer_times())
    report = isinstance(list_records.ask_report(item), list_records.ListReport)
    if include_detail and item.state == list_records.ItemState.CLOSED:
        saved["detail_closed"] = True
    if not (report or has_detail or include_detail):
        return saved
    names = staff_names.StaffNames(members)
    progress = item_progress(item, names, schedule)
    if report or include_detail:
        saved["next_step_html"] = progress.next_step_cell(item, lambda: AnswerLinks(owner, read_links(), item.number))
        saved["next_step_sort"] = progress.next_step.casefold()
    read_closed = read_closed_detail and saved.get("detail_closed", False)
    reviews: ReviewRecords = {}
    if read_closed and closed_with_investigation(item) and review_records is not LinkedReviewRead.FROM_DISK:
        reviews = review_records
    if (has_detail and review_detail_keys(item)) or (read_closed and report):
        try:
            reviews = linked_reviews(reading.root, members, review_records, item)
        except (OSError, ValueError, change_review.ChangeReviewError) as error:
            print(f"review-links List links: {error}", file=sys.stderr)
            if review_records is not LinkedReviewRead.FROM_DISK:
                reviews = linked_reviews(reading.root, members, review_records, item, defer_missing=True)
    changes_html = (render_item_changes(item, changes, change_card_browser(reading.root) if changes.items else None,
                                        frozenset(reply.change.key for reply in replies.linked), members, definition=definition)
                    if read_closed or has_detail else '')
    if read_closed:
        secret = form_secret(reading.root)
        body = closed_detail(entry, local_today, secret, names, progress, replies, reviews=reviews, visibility=visibility,
                             pictures=PictureLinkStore(reading.root), changes_html=changes_html, change_keys=changes.keys, links=read_links(),
                             definition=definition)
        saved.update(detail_html=body, detail_revision="action:" + detail_revision(item, body, secret))
    if has_detail:
        secret = form_secret(reading.root)
        if linked_review_keys(item):
            saved['review_summary_html'] = review_summary(item, reviews, today, change_keys=changes.keys)
        linked_items = ""
        if include_top_band and item.state is list_records.ItemState.WORKING and the_list.allows_work_buttons(owner, item):
            sequence = read_links().group(item, local_today, model=list_settings.Model.NEW)
            linked_items = sequence_html(entry, sequence, members, secret, model=list_settings.Model.NEW, definition=definition)
        body = details(entry, local_today, secret, reviews, names,
                       visibility, replies, plan=plan, linked_items=linked_items, parking_label=parked_until,
                       schedule=schedule, mark=top_priority_mark(top_priority, members, item), progress=progress,
                       routing=the_list.ListQuestionRouting(members), pictures=PictureLinkStore(reading.root),
                       changes_html=changes_html, change_keys=changes.keys, links=read_links(), definition=definition)
        if waiting:
            saved["waiting_details_html"] = body
        if include_detail:
            revision = "action:" + detail_revision(item, body, secret)
            saved.update(detail_html=body, detail_revision=revision)
    return saved


def _shown_item(keeper: staff.StaffId, identity: str,
                update: list_records.UnreadUpdate | list_records.NoUnreadUpdate) -> list_records.ListItem | None:
    """Load the item when the page showed its current unread update."""
    try:
        item = list_records.load(keeper, identity)
    except (OSError, ValueError, list_records.ListError):
        return None
    return item if the_list.unread_update(item) == update else None


def _read_list_before_lock(item: list_records.ListItem) -> None:
    """Read the List into memory for the linked Changes, so that other saves do not wait for that read in the lock."""
    if not item.reviews or not change_store.moved():
        return
    try:
        _ = list_records.read_kept_items(the_list.change_item_records)
    except (OSError, ValueError, list_records.ListError) as error:
        # The read in the lock gives the error to the page.
        print(f"review-links List read before the lock: {error}", file=sys.stderr)


class AnswerReadReply(TypedDict, total=False):
    answer_read: bool
    answer_unread: bool


class StoppedAnswerRead(Enum):
    """The shown answers stay unread. The action itself continues."""

    # A reply that the page did not show came before the last shown reply.
    NEW_ANSWER = "new answer"
    FAILED = "failed"

    @classmethod
    def failed(cls, error: object) -> StoppedAnswerRead:
        """Write the error to the server log. The page shows only that the answer is unread."""
        print(f"review-links answer read failed: {error}", file=sys.stderr)
        return cls.FAILED

    def save(self) -> AnswerReadReply:
        return {"answer_unread": True} if self is StoppedAnswerRead.FAILED else {"answer_read": False}


def _mark_read_after_action(root: Path, keeper: staff.StaffId, identity: str, shown: list_records.ListItem | None,
                            shown_read: ShownReplyRead, *, tell: bool = False) -> list_records.ListItem | StoppedAnswerRead | None:
    """Read what the page showed after the save of the action. A failure never refuses the action."""
    replies_shown = isinstance(shown_read.cutoff, datetime)
    if not replies_shown and (shown is None or not isinstance(shown.unread_at, datetime)):
        return None
    try:
        if not replies_shown:
            return the_list.mark_read_after_action(keeper, identity, shown, tell=tell)
        item = list_records.load(keeper, identity)
        _read_list_before_lock(item)
        # Also read the answers of the linked Changes that the page showed.
        # The read can start a follower. Its start notice goes out after the locks.
        with (the_list.start_notices_after_locks(),
              change_review.linked_answer_read_lock(root) if item.reviews else nullcontext()):
            return the_list.mark_read_after_action(
                keeper, identity, shown, partial(prepare_item_reply_read, root, keeper, shown_read), tell=tell)
    except LinkedAnswerChanged:
        print(f"review-links answer read {identity}: a reply that the page did not show keeps the answers unread",
              file=sys.stderr)
        return StoppedAnswerRead.NEW_ANSWER
    except (OSError, ValueError, list_records.ListError, change_review.ChangeReviewError) as error:
        return StoppedAnswerRead.failed(f"{identity}: {error}")


ANSWER_READ_FIELD = "answer_read"


@dataclass(frozen=True)
class ShownAnswerRead:
    """The answers that the page showed at the press of an action. The save of the action comes before this read."""

    root: Path
    keeper: staff.StaffId
    identity: str
    shown: list_records.ListItem | None
    replies: ShownReplyRead

    def save(self) -> AnswerReadReply:
        read = _mark_read_after_action(self.root, self.keeper, self.identity, self.shown, self.replies)
        return read.save() if isinstance(read, StoppedAnswerRead) else {"answer_read": True}


def split_answer_read(body: bytes) -> tuple[bytes, str]:
    """Take the signed read out of the form of an action. The action keeps the bytes that identify it."""
    start = ANSWER_READ_FIELD.encode() + b"="
    parts = body.split(b"&")
    signed = next((part for part in parts if part.startswith(start)), b"")
    if not signed:
        return body, ""
    fields = parse_qs(signed.decode(errors="replace"), keep_blank_values=True)
    return b"&".join(part for part in parts if not part.startswith(start)), fields[ANSWER_READ_FIELD][0]


def action_was_saved(status: int, reply: Mapping[str, object]) -> bool:
    """Tell if the reply confirms an action or its words. Only then does the server read the shown answers."""
    if reply.get("words_saved") is True:
        return True
    return status == 200 and reply.get("applied") is not False and reply.get("words_delivery") not in ("absent", "lost")


def prepare_answer_read(root: Path, signed: str) -> ShownAnswerRead | StoppedAnswerRead:
    """Compare the shown answers with the item before the save of the action. A failure never refuses the action."""
    try:
        fields = parse_qs(signed, keep_blank_values=True, strict_parsing=True)
        if fields.keys() != {"keeper", "id", "request", "token", "change_read"} or any(len(values) != 1 for values in fields.values()):
            raise question_record.AnswerRefused("Use the answer that this page shows.")
        keeper, identity, _, prefix = _signed_list_request(root, fields)
        replies = shown_reply_read(prefix, fields["change_read"][0])
        return ShownAnswerRead(root, keeper, identity, _shown_item(keeper, identity, prefix.seen_update), replies)
    except (OSError, ValueError, list_records.ListError) as error:
        return StoppedAnswerRead.failed(error)


def recover_answer_read(root: Path, path: str, body: bytes, status: int, reply: Mapping[str, object]) -> Mapping[str, object]:
    """Complete the read of a saved action after a server stop. The action itself is not saved again."""
    if not action_was_saved(status, reply):
        return {}
    action, signed = split_answer_read(body)
    if signed:
        return prepare_answer_read(root, signed).save()
    form = action.decode(errors="replace")
    fields = parse_qs(form, keep_blank_values=True)
    # A form with its own read does not read if only its words were saved.
    if reply.get("applied") is False or not fields.get("change_read", [""])[0]:
        return {}
    if path == go_ledger.GO_PATH:
        try:
            keeper, identity, *_ = _signed_go(root, form)
            seen, replies = _shown_with_go(form)
        except (OSError, ValueError, list_records.ListError) as error:
            return StoppedAnswerRead.failed(error).save()
        return ShownAnswerRead(root, keeper, identity, _shown_item(keeper, identity, seen), replies).save()
    if "token" not in fields or fields.get("action") == ["read"]:
        return {}
    names = ("keeper", "id", "request", "token", "change_read")
    return prepare_answer_read(root, urlencode({name: fields[name][0] for name in names if name in fields})).save()


def _replay_ask(keeper: staff.StaffId, item: list_records.ListItem, receipt: list_records.QuestionRequestReceipt,
                status: change_page.DeliveryStatus) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    if item.state == list_records.ItemState.CLOSED:
        return change_page.NoMessageDelivery()
    question = next((question for question in item.questions
                     if question.question_id == receipt.question_id and question.answer is None), None)
    if question is None:
        return change_page.NoMessageDelivery()
    target = list_question_delivery.list_question_target(keeper, item, question.recipient_id(keeper))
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
        return change_page.question_envelope(page, attempt)


def _submit_ask(keeper: staff.StaffId, identity: str, request: list_records.PageRequest,
                status: change_page.DeliveryStatus, shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute,
                seen: list_records.UnreadUpdate | list_records.NoUnreadUpdate,
                route: the_list.OrdinaryQuestion | the_list.QuestionBack
                ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Serialize the receipt check and submission of List Ask requests."""
    with exclusive(list_records.folder(keeper) / f".{identity}.ask.lock"):
        item = list_records.load(keeper, identity)
        receipt = next((entry.what for entry in item.log
                        if list_records.is_page_source(entry.source) and isinstance(entry.what, list_records.QuestionRequestReceipt)
                        and entry.what.request.request == request.request), None)
        if receipt is None:
            return list_question_delivery.ask_question(keeper, identity, request, status, shown=shown, seen=seen, route=route)
        if not receipt.request.matches(request):
            raise list_records.ListError(list_records.REQUEST_USED_REFUSAL)
        message = list_question_delivery.saved_question(item, request.request)
        if message is not None and message.intent is not None:
            question = next((q for q in item.questions if q.question_id == message.local_question), None)
            if question is not None and question.answer is None:
                saved = list_question_delivery.list_question_target(keeper, item, message.intent.recipient).saved(question)
                with status.locked():
                    if not status.path(saved.page(), saved.source.row).exists():
                        if message.words != request.words:
                            raise list_records.ListError(list_records.REQUEST_USED_REFUSAL)
                        return list_question_delivery.claim_saved_question(keeper, item, message, status)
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
        if list_records.ISO_TIME.fullmatch(until) is None or "T" not in until:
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
    receipt = list_records.PageRequest(request, "park", receipt_words)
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


class ListTokenRefused(question_record.AnswerRefused):
    """The server cannot prove that its page made this form."""


def _check_token(root: Path, keeper: staff.StaffId, identity: str, prefix: str, token: str) -> None:
    try:
        secret = form_secret(root)
    except ValueError as error:
        raise ListTokenRefused(str(error)) from error
    if not any(secrets.compare_digest(token.encode(), signed_token(key, keeper, identity, prefix).encode())
               for key in (secret, bootstrap_form_secret(root))):
        raise ListTokenRefused("the List token does not match this page")


def _signed_list_request(root: Path, fields: dict[str, list[str]], *, token_checked: bool = False
                         ) -> tuple[staff.StaffId, str, str, ListFormRequestPrefix]:
    """Read the address of the form. The server checks the token of a stored press one time, before the store."""
    keeper, identity, request, prefix = _list_request(fields)
    if not token_checked:
        _check_token(root, keeper, identity, prefix.format(), fields["token"][0])
    return keeper, identity, request, prefix


@dataclass(frozen=True)
class ListActionRequest:
    """Identify one signed action on a List item."""

    keeper: staff.StaffId
    identity: str
    request: str

    @classmethod
    def read(cls, root: Path, fields: dict[str, list[str]], *, token_checked: bool = False) -> ListActionRequest:
        if not {"keeper", "id", "request", "token"} <= fields.keys() or any(len(values) != 1 for values in fields.values()):
            raise question_record.AnswerRefused("use the form on this page")
        keeper, identity, request, _ = _signed_list_request(root, fields, token_checked=token_checked)
        return cls(keeper, identity, request)

    def words_notice(self, *,
                     unprepared: the_list.UnpreparedPriorityWords | the_list.RefuseUnpreparedPriorityWords =
                     the_list.UnpreparedPriorityWords.KEEP_UNKNOWN) -> list_records.PageFeedback | the_list.NoPageRequest:
        return the_list.recover_priority_words(self.keeper, self.identity, self.request, unprepared=unprepared)


def start(address: ListActionRequest, *, work_on_now: bool
          ) -> ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Start the item and save one message for the owner."""
    keeper, identity = address.keeper, address.identity
    if work_on_now:
        started = the_list.work_on_now(keeper, identity, address.request)
        feedback = the_list.action_words_notice(started, address.request)
    else:
        started = list_records.load(keeper, identity)
        feedback = the_list.feedback_requests(started).get(address.request)
        if feedback is None:
            if started.state is not list_records.ItemState.WORKING:
                started = the_list.start_item(keeper, identity, {}, source=list_records.PAGE_SOURCE)
            if isinstance(started.owner, list_records.UnassignedOwner):
                return change_page.NoMessageDelivery()
            feedback = the_list.save_feedback(keeper, identity, list_records.PageFeedback(
                address.request, the_list.start_words(keeper, started), action="action-words", recipient=started.owner,
                origin=list_records.PageNoticeOrigin.STUDIO))
    if not isinstance(feedback, list_records.PageFeedback) or feedback.state != "pending":
        return change_page.NoMessageDelivery()
    return ListFeedbackDelivery(keeper, identity, feedback.request)


def action_words_request(root: Path, fields: dict[str, list[str]]) -> ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Read the delivery saved for a signed List action."""
    address = ListActionRequest.read(root, fields)
    notice = address.words_notice()
    if isinstance(notice, list_records.PageFeedback) and notice.can_deliver():
        return ListFeedbackDelivery(address.keeper, address.identity, notice.request)
    return change_page.NoMessageDelivery()


class WordsRetryPreview(TypedDict):
    words: str
    recipients: tuple[str, ...]
    failed: NotRequired[tuple[str, ...]]
    still_missing: NotRequired[tuple[str, ...]]
    """The failed people that a message without a Retry button also misses. A Retry keeps their names."""


class GoWordsRetryPreview(WordsRetryPreview):
    what: str


class SavedWordsRetry(TypedDict):
    kind: Literal["list", "go", "priority", "tell"]
    fields: dict[str, str]
    preview: WordsRetryPreview
    delivery: NotRequired[str]
    """The delivery key of the send that runs now. The page waits for its result."""


def words_preview_members() -> staff.StaffSnapshot:
    """Use saved names when the staff record cannot load."""
    try:
        return staff.snapshot()
    except staff.StaffUnreadable:
        return staff.StaffSnapshot(())


def list_words_preview(keeper: staff.StaffId, notice: list_records.PageFeedback,
                       members: staff.StaffSnapshot, item: list_records.ListItem) -> WordsRetryPreview:
    words = notice.words.partition(new_item_dialog.ACTION_WORDS_HEADING)[2]
    if notice.action == "action-words" and not words:
        words = shown_list_text(notice) if notice.form_words == notice.words else notice.form_words
    if notice.typed_words and notice.action in ("tell", list_records.ReportVerdict.NOT_FIXED):
        words = notice.words
    if notice.typed_words and notice.action == "read" and not words:
        words = notice.form_words
    if notice.typed_words and notice.action == "remove":
        words = notice.words.partition("\n\n")[2]
    names = dict(notice.recipient_names)
    recipients = tuple(recipient_name(recipient, members, names.get(recipient, staff.NAME_UNAVAILABLE))
                       for recipient in notice.remaining_recipients(keeper))
    preview = WordsRetryPreview(words=words, recipients=recipients)
    if missed := notice.failed_recipients:
        notices = the_list.feedback_requests(item)
        missing = notice_failures(notices.values())
        failed = {person: recipient_name(person, members, names.get(person, staff.NAME_UNAVAILABLE))
                  for person in missed if person in missing}
        preview["failed"] = tuple(failed.values())
        # Find the names that stay after the words of each Retry button arrive.
        arrived = {other.request: replace(other, confirmed_recipients=other.confirmed_recipients + other.failed_recipients,
                                          failed_recipients=()) for _, _, other in list_words_with_retry(item)}
        still_missing = notice_failures({**notices, **arrived}.values())
        if kept := tuple(name for person, name in failed.items() if person in still_missing):
            preview["still_missing"] = kept
    return preview


def go_words_preview(entry: go_ledger.GoRecord, members: staff.StaffSnapshot) -> GoWordsRetryPreview:
    pending = pending_go_recipients(entry)
    saved = go_recipient_names(entry)
    names = {person: recipient_name(person, members, saved.get(person, staff.NAME_UNAVAILABLE)) for person in pending}
    preview = GoWordsRetryPreview(words=entry.get("feedback", ""), recipients=tuple(names.values()), what=entry["what"])
    if failed := tuple(name for person, name in names.items() if entry["reported"].get(person)):
        preview["failed"] = failed
    return preview


@dataclass(frozen=True)
class SavedWordsRetries:
    """Only a complete list can confirm that a retry no longer exists."""

    retries: list[SavedWordsRetry]
    complete: bool
    missing: tuple[str, ...] = ()
    lost: tuple[str, ...] = ()
    """The Go requests whose record no longer exists. The browser keeps the words that it has for them."""

    def __iter__(self) -> Iterator[SavedWordsRetry]:
        return iter(self.retries)


_reported_lost_goes: set[str] = set()


def go_record_gone(ledger: Path, error: Exception) -> bool:
    """A missing record is lost only while its folder exists, because a missing folder can come back."""
    return isinstance(error, FileNotFoundError) and (ledger / go_ledger.LEDGER_FOLDER).is_dir()


def go_lost(ledger: Path, ask: list_records.Ask) -> bool:
    """Tell if the server had a record of this Go and has it no longer."""
    if not ask.go_id:
        return False
    try:
        _ = go_ledger.read(ledger, ask.go_id)
    except (OSError, ValueError) as error:
        return go_record_gone(ledger, error)
    return False


GoWordsState = Literal["delivered", "waiting", "stored", "lost", "other", "unsaved", "unknown"]


@dataclass(frozen=True)
class SentGo:
    """The ask, the answer and the words of one Go form."""

    item: str
    ask: str
    answer: str
    words: str


def stored_goes(held: Iterable[bytes], modes: tuple[str, ...] = ("", "lost", "unsent")) -> list[SentGo]:
    """Read the Go forms that the server stored and applies later. A status or retry form saves no words."""
    found: list[SentGo] = []
    for body in held:
        fields = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
        if fields.get("delivery-mode", "") in modes:
            found.append(SentGo(f'{fields.get("keeper", "")}/{fields.get("id", "")}', fields.get("ask", ""),
                                fields.get("answer", ""), fields.get("words", "").strip()))
    return found


def go_words_states(root: Path, ledger: Path, goes: Sequence[str], held: Iterable[bytes] = ()) -> list[GoWordsState]:
    """Return the state of the words of each signed Go, in order. One request reads all the Go words that a page keeps.

    Read `held` before this call, so a send that the server applies during the call shows as stored or as saved.
    """
    stored = stored_goes(held)
    states: list[GoWordsState] = []
    for signed in goes:
        state: GoWordsState = "unknown"
        try:
            state = _go_words_state(root, ledger, signed, stored)
        except (OSError, ValueError) as error:
            print(f"review-links List Go words: {error}", file=sys.stderr)
        states.append(state)
    return states


def closed_go_items(root: Path, goes: Sequence[str]) -> list[bool]:
    """Say for each signed Go if its item is closed. An item that the server cannot read never counts as closed."""
    closed: list[bool] = []
    for signed in goes:
        try:
            keeper, identity, *_ = _signed_go(root, signed)
            closed.append(list_records.load(keeper, identity).state is list_records.ItemState.CLOSED)
        except (OSError, ValueError):
            # go_words_states names this failure in the log.
            closed.append(False)
    return closed


@change_store.session
def go_words_fields(root: Path, goes: Sequence[str]) -> list[bool]:
    """Say for each signed Go if the card of its item has a words field. A failed read gives True, so the words stay with nate."""
    found: list[bool] = []
    for signed in goes:
        item: list_records.ListItem | None = None
        try:
            keeper, identity, *_ = _signed_go(root, signed)
            item = list_records.load(keeper, identity)
            linked: ReviewRecords = (review_page.read_linked_changes(root, set(item.reviews), staff.snapshot(), zone=user_zone())
                                     if waits_for_nate(item) else {})
            replies = unread_item_replies(item, item_changes(ListRecord(keeper, item), linked))
            found.append(has_words_field(item, replies))
        except (OSError, ValueError, change_review.ChangeReviewError) as error:
            if item is not None:
                # go_words_states names a failed read of the item. This error is from the staff or a linked change.
                print(f"review-links List Go words: {error}", file=sys.stderr)
            found.append(True)
    return found


def _go_words_state(root: Path, ledger: Path, signed: str, stored: Sequence[SentGo], *, token_checked: bool = False
                    ) -> GoWordsState:
    """Say that the server has the words only when it has these words with this answer."""
    keeper, identity, ask_id, _, words, answer = _signed_go(root, signed, token_checked=token_checked)
    sent = SentGo(f"{keeper}/{identity}", ask_id, answer, words)
    ask = None
    if list_records.item_store(keeper).path(identity).is_file():
        item = list_records.load(keeper, identity)
        ask = next((ask for ask in item.asks if ask.ask_id == ask_id), None)
        action = unapplied_saves.button_name(go_ledger.GO_PATH, parse_qs(signed, keep_blank_values=True))
        if unapplied_saves.has_words(ledger, keeper, item, ask_id, action, words):
            return "delivered"
    saved = bool(ask and ask.go_id)
    same_answer = ask is not None and answer == (ask.status.answer if isinstance(ask.status, list_records.ChoiceAnswered) else "")
    lost = ask is not None and go_lost(ledger, ask)
    if ask is not None and saved and same_answer and not lost:
        entry = go_ledger.read(ledger, ask.go_id)
        if entry.get("feedback", "") == words:
            if not pending_go_recipients(entry):
                return "delivered"
            # A send that still runs is not unconfirmed.
            return "stored" if go_ledger.sending(entry) else "waiting"
    if sent in stored:
        return "stored"
    if lost and same_answer:
        return "lost"
    if saved or any((form.item, form.ask) == (sent.item, sent.ask) for form in stored):
        return "other"
    return "unsaved"


def saved_words_retries(root: Path, ledger: Path, fields: dict[str, list[str]],
                        sends: Mapping[str, str] | None = None) -> SavedWordsRetries:
    """Return signed retries for the saved words on one List item.

    `sends` has the delivery key of each send that runs now, by its request. None means that the caller knows no running send.
    """
    sends = sends or {}
    if not {"keeper", "id", "request", "token"} <= fields.keys() or any(len(values) != 1 for values in fields.values()):
        raise question_record.AnswerRefused("use the form on this page")
    keeper, identity, _, _ = _signed_list_request(root, fields)
    item = list_records.load(keeper, identity)
    secret = form_secret(root)
    members = words_preview_members()
    retries: list[SavedWordsRetry] = []
    lost: list[str] = []
    complete = True
    missing = notice_failures(the_list.feedback_requests(item).values())
    for request, prefix, notice in list_words_with_retry(item):
        token = signed_token(secret, keeper, identity, prefix.format())
        kind = "priority" if isinstance(notice.priority, list_records.PriorityWordsRequest) else "list"
        if notice.typed_words and notice.action == "tell":
            kind = "tell"
        retry = SavedWordsRetry(kind=kind, fields=dict(keeper=keeper, id=identity, request=request, token=token),
                                preview=list_words_preview(keeper, notice, members, item))
        if request in sends:
            retry["delivery"] = sends[request]
        retries.append(retry)
    for ask in item.asks:
        if not ask.go_id:
            continue
        try:
            entry = go_ledger.read(ledger, ask.go_id)
        except (OSError, ValueError) as error:
            # Another read cannot find a record that is gone. A missing folder can come back.
            gone = go_record_gone(ledger, error)
            if not gone or ask.go_id not in _reported_lost_goes:
                print(f"review-links List Go {ask.go_id}: {error}", file=sys.stderr)
            if gone:
                _reported_lost_goes.add(ask.go_id)
                lost.append(ask.ask_id)
            else:
                complete = False
            continue
        if (entry["go_id"], entry["item"], entry["ask"], entry["target"], entry["what"]) != (
                ask.go_id, f"{keeper}/{identity}", ask.ask_id, ask.target, ask.what):
            print(f"review-links List Go {ask.go_id}: record does not match the request", file=sys.stderr)
            complete = False
            continue
        sending = go_ledger.sending(entry)
        if sending and ask.ask_id not in sends:
            complete = False
            continue
        preview = go_words_preview(entry, members)
        if not preview["words"] or not preview["recipients"]:
            complete = complete and not sending
            continue
        token = signed_token(secret, keeper, identity, go_ledger.token_prefix(ask.ask_id))
        retry_fields = dict(keeper=keeper, id=identity, ask=ask.ask_id, token=token, words=preview["words"])
        if isinstance(ask.status, list_records.ChoiceAnswered):
            retry_fields["answer"] = ask.status.answer
        retry = SavedWordsRetry(kind="go", fields=retry_fields, preview=preview)
        if ask.ask_id in sends:
            retry["delivery"] = sends[ask.ask_id]
        retries.append(retry)
    return SavedWordsRetries(retries, complete, tuple(recipient_name(person, members, name) for person, name in missing.items()),
                             tuple(lost))


@dataclass(frozen=True)
class RepairFeedbackDelivery(ListFeedbackDelivery):
    """Deliver a saved Not fixed verdict."""


def words_delivery_status(delivery: ListFeedbackDelivery) -> change_page.DeliveryOutcome:
    item = list_records.load(delivery.keeper, delivery.identity)
    notice = the_list.feedback_requests(item).get(delivery.request)
    if notice is not None and notice.state == "sent" and not notice.action_words_unconfirmed:
        return change_page.DeliveryConfirmed()
    if notice is not None and (notice.state == "alerted" or notice.failed_recipients):
        if missed := notice.failed_recipients:
            return change_page.FailedDelivery(delivery.request, list_records.folder(delivery.keeper) / f"{item.id}.md",
                                              item.id, missing_names(missed, staff.snapshot(), notice.recipient_names))
        return change_page.FailedDelivery(delivery.request, list_records.folder(delivery.keeper) / f"{item.id}.md",
                                          item.id, "The showrunner was alerted.")
    return change_page.DeliveryUnconfirmed()


_SCHEDULE_FORM_FIELDS = {"scope", "run", "schedule_words", "repeat", "schedule_revision"}


def list_action_fields(body: str, *, accepted_hold: bool = False) -> dict[str, list[str]]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {"keeper", "id", "request", "token", "action", "words", "until"}
    if fields.get("action") == ["approve-plan"]:
        required.add("revision")
    if fields.get("action") == ["question"] and "question_id" in fields:
        required.add("question_id")
    if fields.get("action") == ["answer-question"]:
        required.update(("question_id", "answer"))
    if fields.get("action") == ["turn-into"]:
        required.add("target")
        if fields.get("target") == ["Task"]:
            required.add("assignee_id")
    elif fields.get("action") == [work_item_action(the_list.WorkItemKind.TASK)]:
        required.add("assignee_id")
    joined_sources: set[str] = (
        {PICTURE_DELETE_SOURCE} if accepted_hold and fields.get("action") == ["delete-picture"] else set())
    if (not required <= fields.keys()
            or fields.keys() - required - _SCHEDULE_FORM_FIELDS - {"change_read"} - joined_sources
            or any(len(values) != 1 for name, values in fields.items() if name not in joined_sources)):
        raise question_record.AnswerRefused("use the form on this page")
    if fields["action"] == ["approve-plan"] and (
            not re.fullmatch(r"[0-9a-f]{64}", fields["revision"][0])
            or fields["words"][0] not in ("Work on now", "Add to queue")):
        raise question_record.AnswerRefused("use the form on this page")
    return fields


PICTURE_DELETE_HOLD = "picture-delete"
PICTURE_DELETE_SOURCE = "picture_source"


def validate_held_action(body: str) -> None:
    """Check the stored form after admission checked its signature."""
    fields = list_action_fields(body)
    if fields["action"] == ["delete-picture"]:
        raise question_record.AnswerRefused("Use the picture delete button in the Links box.")


@dataclass(frozen=True)
class SignedPictureDelete:
    picture: str
    item_key: str


def validate_held_picture_delete(root: Path, body: str) -> SignedPictureDelete:
    fields = list_action_fields(body)
    keeper, identity, _, _ = _signed_list_request(root, fields)
    if fields["action"] != ["delete-picture"]:
        raise question_record.AnswerRefused("Use the picture delete button in the Links box.")
    picture = fields["words"][0]
    if not image_store.IDENTITY.fullmatch(picture):
        raise question_record.AnswerRefused("Use the picture shown in the Links box.")
    return SignedPictureDelete(picture, f"{keeper}/{identity}")


def delete_list_picture(root: Path, entry: ListRecord, picture: str) -> None:
    if not image_store.IDENTITY.fullmatch(picture):
        raise question_record.AnswerRefused("Use the picture shown in the Links box.")
    item = entry.item
    names = staff_names.read()
    progress = item_progress(item, names, schedule_display(item))
    log = item_log(entry, the_list.now().astimezone(user_zone()), names, frozenset())
    for row in item_link_rows(entry, log, progress.next_step, PictureLinkStore(root)):
        if not isinstance(row.picture, PlainItemLink) and row.picture["id"] == picture:
            images.delete(root, picture)
            return
    raise the_list.ActionChanged("The picture is no longer in this item's Links box.")


def delete_picture_from_sources(root: Path, picture: str, sources: Iterable[str]) -> None:
    refusal: ValueError | OSError = question_record.AnswerRefused("The picture is no longer in this item's Links box.")
    for key in sources:
        keeper_id, identity = key.split("/", 1)
        keeper = staff.StaffId(keeper_id)
        try:
            item = list_records.load(keeper, identity)
        except (OSError, list_records.ListError) as error:
            refusal = error
            continue
        try:
            delete_list_picture(root, ListRecord(keeper, item), picture)
        except question_record.AnswerRefused as error:
            refusal = error
        else:
            return
    raise refusal


def _approve_plan(keeper: staff.StaffId, identity: str, revision: str, button: plan_approval.ApprovalButton,
                  request: str, status: change_page.DeliveryStatus, model: list_settings.Model
                  ) -> PlanApprovalDelivery | change_page.NoMessageDelivery:
    text = plan_approval.approved_text(keeper, revision).read_bytes().decode("utf-8")
    result = plan_approval.approve(keeper, identity, text, button, request)
    if model is list_settings.Model.OLD:
        press = plan_press.read(keeper, identity)
        if isinstance(press, plan_press.OpenPress) and press.request == request:
            return PlanApprovalDelivery((), pending=True)
        return change_page.NoMessageDelivery()
    needs_retry = not result.approved
    producer: list_records.PageFeedback | the_list.NoPageRequest = the_list.NoPageRequest.ABSENT
    if result.approved:
        # An open press can still find a problem. The producer gets all of them in one notice.
        try:
            producer = plan_approval.save_producer_notice(keeper, identity, result.for_producer, request)
        except (list_records.ListError, OSError) as error:
            plan_approval.print_error(request, f"Plan notice {identity}", error)
            needs_retry = True
    notices: list[ListFeedbackDelivery] = []

    def pending(item_id: str, key: str) -> None:
        try:
            item = list_records.load(keeper, item_id)
        except (OSError, ValueError) as error:
            print(f"review-links Plan notice {item_id}: retry the read at delivery. {error!r}", file=sys.stderr)
            notices.append(ListFeedbackDelivery(keeper, item_id, key))
            return
        notice = _notice_delivery(keeper, item, key, status)
        if isinstance(notice, ListFeedbackDelivery):
            notices.append(notice)

    for line in (*result.earlier, *result.lines):
        if isinstance(line.result, plan_approval.Started):
            pending(f"L{line.number}", line.result.notice)
    if isinstance(producer, list_records.PageFeedback):
        pending(identity, producer.request)
    if needs_retry:
        return PlanApprovalDelivery(tuple(notices), pending=True)
    if not notices:
        return change_page.NoMessageDelivery()
    return PlanApprovalDelivery(tuple(notices))


def _saved_plan_press(body: str) -> tuple[str, plan_press.OpenPress | plan_press.CompletePress] | None:
    """Give the Plan and its press when the press file has this request."""
    fields = parse_qs(body)
    if fields.get("action") != ["approve-plan"]:
        return None
    try:
        keeper, identity, request, _ = _list_request(fields)
        press = plan_press.read(keeper, identity)
    except (KeyError, OSError, ValueError):
        return None
    return (identity, press) if not isinstance(press, plan_press.NoPress) and press.request == request else None


def save_action(root: Path, body: str, status: change_page.DeliveryStatus | None = None, *,
                review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK,
                include_detail: bool = False, accepted_hold: bool = False, token_checked: bool = False,
                top_priority: TopPriority = TopPriority.HIDDEN) -> tuple[ListActionSubmission, SavedActionState | None]:
    """Save an item action. An error keeps the request of a saved Plan press, so the server repeats it."""
    try:
        return _save_action(root, body, status, review_records=review_records, include_detail=include_detail,
                            accepted_hold=accepted_hold, token_checked=token_checked, top_priority=top_priority)
    except (OSError, ValueError, staff.StaffRefused) as error:
        saved = _saved_plan_press(body)
        # A complete press has no work that a refused request must repeat.
        if saved is None or isinstance(saved[1], plan_press.CompletePress) and isinstance(error, question_record.AnswerRefused):
            raise
        plan, press = saved
        plan_approval.print_error(press.request, f"Plan press {plan}", error)
        return PlanApprovalDelivery((), pending=True), None


def _save_action(root: Path, body: str, status: change_page.DeliveryStatus | None, *,
                 review_records: ImmediateReviewRecords, include_detail: bool, accepted_hold: bool, token_checked: bool,
                 top_priority: TopPriority) -> tuple[ListActionSubmission, SavedActionState | None]:
    """Save an item action after the server checks its token."""
    fields = list_action_fields(body, accepted_hold=accepted_hold)
    keeper, identity, request, prefix = _signed_list_request(root, fields, token_checked=accepted_hold or token_checked)
    action, words, until = fields["action"][0], fields["words"][0], fields["until"][0]
    if action == "remove":
        words = words if words.strip() else ""
    elif action in ("read", "park", "unpark", "unpause", "unschedule", "start-now", "top"):
        words = new_item_dialog.optional_feedback(words)
    elif action != list_records.ReportVerdict.NOT_FIXED:
        words = words.strip()
    if action in ("top", "clear-top") and top_priority is TopPriority.HIDDEN:
        raise question_record.AnswerRefused("this page has no top priority items")
    changed_item: list_records.ListItem | None = None
    removed_tags: list[str] = []
    edits_tags = action in (ListTagAction.ADD, ListTagAction.REMOVE)
    edits_links = action in ("sequence-unlink", "sequence-add", "unlink-item", "undo-unlink-item",
                             "link-order", "link-item", "start-delay")
    edits_title = action == "edit-title"
    edits_description = action == "edit-description"
    kind = None
    model: list_settings.Model | Literal["read"] = "read"
    if action in {"schedule", "unschedule", "start-now", "remove", "park"}:
        submitted = SchedulePageAction.parse(fields)
    else:
        if fields.keys() & _SCHEDULE_FORM_FIELDS:
            raise question_record.AnswerRefused("use the form on this page")
        submitted = SchedulePageAction(the_list.ScheduleScope.UNSPECIFIED, 0, "", KeepRepeat.UNCHANGED)
    # Each page action marks what nate saw as read. Mark read reads with its own checks.
    # The Undo of a title edit does not read. A tag removal reads when its Undo time ends. Both come without `change_read`.
    reads = action != "read" and ("change_read" in fields or not (edits_tags or edits_title))
    shown = _shown_item(keeper, identity, prefix.seen_update) if reads else None
    shown_read = (shown_reply_read(prefix, fields["change_read"][0]) if "change_read" in fields
                  else ShownReplyRead(list_records.NoTimestamp.UNSET))
    delivery: ListActionSubmission
    if action == "approve-plan":
        model = list_settings.read_model(list_records.folder(keeper))
        status = status or change_page.DeliveryStatus(root)
        delivery = _approve_plan(keeper, identity, fields["revision"][0],
                                 cast(plan_approval.ApprovalButton, words), request, status, model)
    elif action == SHOWN_READ_ACTION:
        delivery = change_page.NoMessageDelivery()
    elif action == "delete-picture":
        delete_picture_from_sources(root, words, (f"{keeper}/{identity}", *fields.get(PICTURE_DELETE_SOURCE, ())))
        delivery = change_page.NoMessageDelivery()
    elif edits_tags:
        tag = list_records.Tag(fields["words"][0])
        if action == ListTagAction.ADD:
            changed_item = the_list.add_tag(keeper, identity, tag, source=list_records.PAGE_SOURCE)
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
        changed_item = the_list.save_related_item_action(keeper, identity, list_records.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "link-order":
        changed_item = the_list.save_link_order(keeper, identity, list_records.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "link-item":
        changed_item = the_list.save_link_item(keeper, identity, list_records.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action in ("sequence-add", "sequence-unlink"):
        save = the_list.save_sequence_add if action == "sequence-add" else the_list.save_sequence_unlink
        changed_item = save(keeper, identity, list_records.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "start-delay":
        changed_item = the_list.save_start_delay(keeper, identity, list_records.PageRequest(request, action, words))
        delivery = change_page.NoMessageDelivery()
    elif action == "work-on-now":
        delivery = start(ListActionRequest(keeper, identity, request), work_on_now=True)
    elif action == "add-to-queue":
        page = list_records.PageRequest(request, "add-to-queue", "Add to queue")
        changed_item = the_list.queue_item(keeper, identity, top=False, source=list_records.PAGE_SOURCE, page=page)
        delivery = change_page.NoMessageDelivery()
    elif action == "choose-mockup":
        changed_item = the_list.choose_mockup(keeper, identity, list_design.MockupChoice(words), request)
        delivery = change_page.NoMessageDelivery()
    elif action == "unpause":
        changed_item = the_list.unpause_item(keeper, identity, request, words)
        notice = _notice_delivery(keeper, changed_item, request, status or change_page.DeliveryStatus(root))
        delivery = _with_action_words(keeper, changed_item, request, notice, words)
    elif action == "question":
        route = (the_list.QuestionBack(fields["question_id"][0]) if "question_id" in fields
                 else the_list.OrdinaryQuestion.ASK)
        if route is the_list.OrdinaryQuestion.ASK and list_records.load(keeper, identity).state is list_records.ItemState.SCHEDULED:
            raise question_record.AnswerRefused("Ask the question after the item starts.")
        status = change_page.DeliveryStatus(root) if status is None else status
        question = _submit_ask(keeper, identity, list_records.PageRequest(request, "question", words), status,
                               prefix.ask_signature, prefix.seen_update, route)
        delivery = ListQuestionDelivery(question, status) if isinstance(question, change_page.MessageDelivery) else question
    elif action == "answer-question":
        value = fields["answer"][0]
        answer = list_records.WordsOnly.ANSWER if value == "words" else list_records.FoundWorkAnswer(value)
        question_id = fields["question_id"][0]
        changed_item = the_list.answer_question(keeper, identity, question_id, answer,
                                                new_item_dialog.optional_feedback(words), request)
        unapplied_saves.clear(root, keeper, identity, question_id)
        saved_request = the_list.answer_request(changed_item, question_id)
        delivery = _notice_delivery(keeper, changed_item, saved_request, status or change_page.DeliveryStatus(root))
    elif action == "turn-into":
        model = list_settings.read_model(list_records.folder(keeper))
        kind = list_records.ItemType(fields["target"][0])
        assignment = (the_list.TaskAssignment(staff.StaffId(fields["assignee_id"][0]), request)
                      if kind is list_records.ItemType.TASK else the_list.WorkItemAssignment.KEEP)
        changed_item = the_list.turn_into(keeper, identity, kind, request, assignment=assignment)
        status = status or change_page.DeliveryStatus(root)
        delivery = _notice_delivery(keeper, changed_item, request, status)
        if kind is list_records.ItemType.TASK:
            former = _notice_delivery(keeper, changed_item, request + "-former", status)
            if isinstance(former, ListFeedbackDelivery):
                delivery = ListActionWithWords(delivery, former)
    elif (kind := work_item_kind(action)) is not None:
        model = list_settings.read_model(list_records.folder(keeper))
        if model is list_settings.Model.NEW:
            raise list_records.ListError("Use Turn into on this item.")
        assignment = (the_list.TaskAssignment(staff.StaffId(fields["assignee_id"][0]), request)
                      if kind is the_list.WorkItemKind.TASK else the_list.WorkItemAssignment.KEEP)
        changed_item = the_list.make_work_item(keeper, identity, kind, source=list_records.PAGE_SOURCE, assignment=assignment)
        delivery = (_notice_delivery(keeper, changed_item, request, status or change_page.DeliveryStatus(root))
                    if kind is the_list.WorkItemKind.TASK else change_page.NoMessageDelivery())
    elif action == "read":
        shown_read = shown_reply_read(prefix, fields.get("change_read", [""])[0])
        _read_list_before_lock(list_records.load(keeper, identity))
        with the_list.start_notices_after_locks(), change_review.linked_answer_read_lock(root):
            read_edit = the_list.mark_read_edit(keeper, identity, source=list_records.PAGE_SOURCE, update=prefix.seen_update,
                page_request=list_records.PageRequest(request, "read", words),
                signed_recipient=prefix.recipient,
                prepare_reply_read=partial(prepare_item_reply_read, root, keeper, shown_read, moves_question=True))
        delivery = _with_action_words(keeper, read_edit.item, request,
                                      _notice_delivery(keeper, read_edit.item, request, status or change_page.DeliveryStatus(root)), words)
    else:
        delivery = _submit_action(root, keeper, identity, request, prefix, action, words, until, status, submitted)
    # A refused Top does not save its words, so it reads nothing. It can have started the item.
    read = (_mark_read_after_action(root, keeper, identity, shown, shown_read, tell=action == "tell")
            if reads and delivery is not RefusedPriorityWords.NOT_SAVED else None)
    if isinstance(read, list_records.ListItem):
        changed_item = read
    if isinstance(delivery, PlanApprovalDelivery) and delivery.pending:
        return delivery, None
    # The page needs no state after a picture deletion, but it must know about a failed read.
    if (not include_detail and action != "approve-plan"
            or action == "delete-picture" and read is not StoppedAnswerRead.FAILED):
        return delivery, None
    try:
        item = changed_item if changed_item is not None else list_records.load(keeper, identity)
        definition = workflow.read()
        if model == "read":
            model = list_settings.read_model(list_records.folder(keeper))
        read_links = cache(partial(ListLinks.loaded, keeper))
        state = action_state(keeper, item, status=status, review_records=review_records, model=model, read_links=read_links,
                             not_fixed_request=request if action == list_records.ReportVerdict.NOT_FIXED else "",
                             include_detail=include_detail and not (edits_tags or edits_links or edits_title or edits_description),
                             top_priority=top_priority,
                             include_top_band=action == "top" and delivery is not RefusedPriorityWords.NOT_SAVED,
                             read_closed_detail=action == "read", definition=definition)
        if read is StoppedAnswerRead.FAILED:
            state["answer_unread"] = True
        if edits_tags:
            state["tags"] = [tag.text for tag in item.tags]
            state["removed_tags"] = removed_tags
        if edits_title or kind is not None:
            state["title"] = item.title
            state["title_sort"] = item.title.casefold()
        if kind is not None:
            current_type = list_records.item_type(item)
            state["item_type"] = type_value(current_type)
            state["type_icon_html"] = type_icon(current_type, model=model, definition=definition)
            state["tags"] = [tag.text for tag in item.tags]
        if kind is the_list.WorkItemKind.TASK or kind in (list_records.ItemType.TASK, list_records.ItemType.PLAN):
            names = staff_names.StaffNames(staff.snapshot())
            cell, sort, search = owner_displays(names, {})(ListRecord(keeper, item))
            producer = owner_name(names.members, item.producer)
            state["task_assignment"] = TaskRowAssignment(
                owner=record_table.identity_value(item.owner), owner_html=cell, owner_sort=sort, owner_name=search,
                producer=record_table.identity_value(item.producer), producer_html=names.html(item.producer, producer),
                producer_sort=producer.casefold())
        if edits_description:
            state["description"] = the_list.item_description(item)
            with conf.one_read_per_file():
                state["description_html"] = description_body_html(item, AnswerLinks(keeper, read_links(), item.number))
        if edits_links:
            entry = ListRecord(keeper, item)
            today = the_list.now().astimezone(user_zone())
            with conf.one_read_per_file():
                sequence = read_links().group(item, today, model=model)
            state["sequence_key"] = entry.key
            state["sequence_html"] = sequence_html(entry, sequence, staff.snapshot(), form_secret(root), model=model, definition=definition)
            reload = f'{PAGE_PATH}?item={quote(str(keeper) + "/" + item.id, safe="")}&amp;reveal=1'
            state["linked_items_html"] = ('<section data-linked-items><h3>Sequence</h3>'
                                          + f'<a href="{reload}">'
                                          + 'Reload this item to manage the Sequence</a></section>')
    except Exception as error:
        print(f"review-links List saved {identity}: {error}", file=sys.stderr)
        return delivery, None
    return delivery, state


def top_starts_work(keeper: staff.StaffId, item: list_records.ListItem) -> bool:
    """Tell if Make top priority also starts the work of this item."""
    return (item.state in (list_records.ItemState.NEW, list_records.ItemState.QUEUED)
            and not isinstance(item.owner, list_records.UnassignedOwner) and the_list.allows_work_buttons(keeper, item))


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
        if prefix.priority is NoSignedPriority.ABSENT or prefix.priority_producer is list_records.LegacyFeedbackRecipient.KEEPER:
            raise question_record.AnswerRefused("Open the item again to clear its top priority.")
        _ = the_list.clear_top_priority(keeper, identity, observed=the_list.ObservedTopPriority(prefix.priority_producer, prefix.priority))
        return change_page.NoMessageDelivery()
    item = list_records.load(keeper, identity)
    if action in (list_records.ReportVerdict.WORKS, list_records.ReportVerdict.NOT_FIXED):
        verdict = list_records.ReportVerdict(action)
        if verdict is list_records.ReportVerdict.WORKS:
            words = new_item_dialog.optional_feedback(words) if list_records.item_type(item) is list_records.ItemType.BUG else ""
        changed = the_list.check_report(keeper, identity, verdict, words, request=request, revision=prefix.repair)
        if verdict is list_records.ReportVerdict.NOT_FIXED:
            return RepairFeedbackDelivery(keeper, identity, request)
        return _with_action_words(keeper, changed, request, change_page.NoMessageDelivery(), words)
    if action == "remove":
        one_run = submitted.scope is the_list.ScheduleScope.THIS
        target = f"run {submitted.run_number} of item {item.number}" if one_run else f"item {item.number}"
        saved_words = submitted.receipt_words(action, words) if submitted.scope else words
        recipient = prefix.recipient if item.state is list_records.ItemState.SCHEDULED else list_records.LegacyFeedbackRecipient.KEEPER
        message = f"Studio: nate closed {target}." + (f"\n\n{words}" if words else "")
        receipt = the_list.remove_receipt(item, request)
        if receipt is not the_list.NoPageRequest.ABSENT:
            message = receipt.words
            trimmed = words.strip()
            legacy_words = submitted.receipt_words(action, trimmed) if submitted.scope else trimmed
            if picture_links.same_request_words((receipt.form_words, legacy_words)):
                saved_words = legacy_words
        notice = the_list.PageItemNotice(request, message, "remove", saved_words, recipient=recipient)
        changed = the_list.close(keeper, identity, words or "Closed by nate on the Studio.", source=list_records.PAGE_SOURCE,
                                 notice=notice, schedule_scope=submitted.scope, expected_schedule=expected)
    elif action == "park":
        if until != list_records.ParkUntilDelivered.DELIVERED and list_records.ISO_TIME.fullmatch(until) is None:
            raise question_record.AnswerRefused("choose Until delivered, a parking date, or a time with a UTC offset")
        zone = user_zone()

        def save_park(parked_until: datetime | list_records.ParkUntilDelivered,
                      check_deadline: Callable[[datetime], None] | None = None) -> list_records.ListItem:
            label = parking_notice_label(parked_until, zone)
            saved_words = submitted.receipt_words(action, words) if submitted.scope else words
            previous_recipient = (prefix.recipient if item.state is list_records.ItemState.SCHEDULED
                                  else list_records.LegacyFeedbackRecipient.KEEPER)
            message = f"Studio: nate parked item {item.number} {label}."
            notice = the_list.PageItemNotice(request, message, "park", saved_words, recipient=previous_recipient)
            return the_list.park(keeper, identity, parked_until, source=list_records.PAGE_SOURCE,
                                 notice=notice, check_deadline=check_deadline, action_words=words,
                                 schedule_scope=submitted.scope, expected_schedule=expected)

        changed = (save_park(list_records.ParkUntilDelivered.DELIVERED) if until == list_records.ParkUntilDelivered.DELIVERED
                   else review_actions.save_timed_park(until, zone, save_park, require_offset=len(until) != 10))
    elif action == "unpark":
        notice = the_list.PageItemNotice(request, f"Studio: nate unparked item {item.number}.", "unpark", words)
        changed = the_list.unpark(keeper, identity, source=list_records.PAGE_SOURCE, notice=notice, action_words=words).item
    elif action == "top":
        start_key = the_list.priority_start_key(request)
        starts = top_starts_work(keeper, item)
        retry = the_list.has_priority_start(item, request)
        notice = (start(ListActionRequest(keeper, identity, start_key), work_on_now=True)
                  if starts or retry else change_page.NoMessageDelivery())
        try:
            if not words:
                _ = the_list.make_top_priority(keeper, identity, page_request=request)
                return notice
            saved = the_list.save_priority_words(keeper, identity, request, words)
        except (ValueError, OSError) as error:
            if not (starts or retry):
                raise
            deliver(notice)
            if isinstance(error, (OSError, the_list.ActionChanged, conf.Unusable)):
                raise
            raise list_records.ListError(f"{identity} started. The top priority save failed. {error}") from error
        if saved.notice.can_deliver():
            outcome = "saved" if isinstance(saved.notice.priority, list_records.PriorityWordsRequest) else "unknown"
            delivery = ListFeedbackDelivery(keeper, identity, saved.notice.request)
            if isinstance(notice, ListFeedbackDelivery):
                return PriorityWithStart(delivery, saved.new_request, outcome, notice)
            return PriorityWordsDelivery(delivery, saved.new_request, outcome)
        deliver(notice)
        return RefusedPriorityWords.NOT_SAVED
    elif action == "tell" and words:
        saved = the_list.save_feedback(keeper, identity, list_records.PageFeedback(
            request, words, read_update=prefix.seen_update, recipient=prefix.recipient,
            origin=list_records.PageNoticeOrigin.STUDIO))
        return ListFeedbackDelivery(keeper, identity, saved.request)
    else:
        recipient = keeper if prefix.recipient is list_records.LegacyFeedbackRecipient.KEEPER else prefix.recipient
        raise question_record.AnswerRefused(f"Enter words for {owner_name(staff.snapshot(), recipient)}.")
    delivery = _notice_delivery(keeper, changed, request, status or change_page.DeliveryStatus(root))
    if action == "unpark":
        outcome = (UnparkOutcome(the_list.unpark_no_change_reason(changed, request).value)
                   if request not in the_list.feedback_requests(changed) else UnparkOutcome.CLEARED)
        return _with_action_words(keeper, changed, request, ListUnparkSubmission(outcome, delivery), words)
    return _with_action_words(keeper, changed, request, delivery, words if action in ("park", "remove") else "")


def _with_action_words(keeper: staff.StaffId, item: list_records.ListItem, request: str,
                       action: ListActionNotice, words: str) -> ListActionSubmission:
    if words and isinstance(notice := the_list.action_words_notice(item, request), list_records.PageFeedback) and notice.can_deliver():
        primary = action.delivery if isinstance(action, ListUnparkSubmission) else action
        delivery = (primary if isinstance(primary, ListFeedbackDelivery) and primary.request == notice.request
                    else ListFeedbackDelivery(keeper, item.id, notice.request))
        return ListActionWithWords(action, delivery)
    return action


def _notice_delivery(keeper: staff.StaffId, item: list_records.ListItem, request: str,
                     status: change_page.DeliveryStatus) -> ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Send the notice that an item action saved, if it is still pending."""
    notice = the_list.feedback_requests(item).get(request)
    if notice is None or not notice.can_deliver() or notice.state == "sent":
        return change_page.NoMessageDelivery()
    if notice.action is list_records.ReportVerdict.NOT_FIXED:
        return RepairFeedbackDelivery(keeper, item.id, request)
    if notice.studio_save_notice or (notice.typed_words and notice.action == "park"):
        return review_actions.StudioNoticeDelivery(keeper, item.id, request, status)
    if notice.state == "pending" or notice.retry_after_alert:
        return ListFeedbackDelivery(keeper, item.id, request)
    return change_page.NoMessageDelivery()


def alert_showrunners(item: list_records.ListItem, members: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """Find the first showrunner above the item owner without session or document reads."""
    return () if isinstance(item.owner, list_records.UnassignedOwner) else change_page.staff_showrunner(item.owner, members)


def delivery_alert_targets(keeper: staff.StaffId, item: list_records.ListItem, members: staff.StaffSnapshot,
                           failures: list[change_page.DeliveryFailure]) -> tuple[staff.StaffId, ...]:
    """Prefer the showrunners whose own delivery did not fail."""
    missed = {failure.recipient for failure in failures}
    runners = tuple(row for row in alert_showrunners(item, members) if row.id in members.rows_by_id)
    available = tuple(row.id for row in runners if row.id not in missed)
    if available:
        return available
    for person in (item.producer, keeper):
        if person not in missed and person in members.rows_by_id:
            return (person,)
    for runner in runners:
        parent = members.parent_of(runner)
        if parent:
            for row in change_page.staff_showrunner(parent.id, members):
                if row.id not in missed and row.id in members.rows_by_id:
                    return (row.id,)
    if runners:
        return (runners[0].id,)
    return next(((person,) for person in (keeper, item.producer, *missed)
                 if isinstance(person, str) and person in members.rows_by_id), ())


def send_to_recipients(people: tuple[staff.StaffId, ...], text: str, key: str, members: staff.StaffSnapshot, *,
                       confirm: bool = True, pending: set[staff.StaffId] | None = None) -> list[change_page.DeliveryFailure]:
    failures: list[change_page.DeliveryFailure] = []
    for person in people:
        if person not in members.rows_by_id:
            if not former_owner.former_owner_received(key, person):
                notice_alerts.start_group(key, person, members)
                failures.append(change_page.DeliveryFailure(person, staff.NAME_UNAVAILABLE))
        else:
            notice_alerts.start_group(key, person, members)
            with unrouted_alert.limited_list_sends():
                failures.extend(change_page.send_once(change_page.SENDER, (person,), text, key=key,
                                                       confirm=confirm, pending_recipients=pending))
    return failures


def recipient_name(person: staff.StaffId, members: staff.StaffSnapshot, saved: str) -> str:
    row = members.by_id(person)
    return row.name if row else saved


def missing_names(people: Iterable[staff.StaffId], members: staff.StaffSnapshot,
                  saved: Iterable[tuple[staff.StaffId, str]] = ()) -> str:
    names = dict(saved)
    return ", ".join(recipient_name(person, members, names.get(person, staff.NAME_UNAVAILABLE))
                     for person in dict.fromkeys(people))


def deliver(submission: ListActionSubmission) -> None:
    _ = deliver_with_outcome(submission)


def missing_recipients(recipients: tuple[staff.StaffId, ...], previous: tuple[staff.StaffId, ...],
                       failures: list[change_page.DeliveryFailure], no_new_name: set[staff.StaffId]) -> tuple[staff.StaffId, ...]:
    """Only arrival clears a failure, even when the sender holds a new copy."""
    missing = {failure.recipient for failure in failures
               if not isinstance(failure, change_page.UnconfirmedDelivery)
               or failure.not_arrived or failure.recipient in previous
               or failure.stopped and failure.recipient not in no_new_name}
    return tuple(person for person in recipients if person in missing)


def feedback_key(source: Path, item: list_records.ListItem, feedback: list_records.PageFeedback) -> str:
    if feedback.action == "follower-start":
        return feedback.request
    if isinstance(feedback.priority, list_records.PriorityWordsRequest):
        return feedback.priority.delivery_key.value
    return change_page.review_delivery_key(source, item.id, feedback.request)


NOTICE_LOCK_SECONDS = 2


def apply_notices(keeper: staff.StaffId, item: list_records.ListItem, members: staff.StaffSnapshot,
                  key: str, recipients: tuple[staff.StaffId, ...], failures: list[change_page.DeliveryFailure],
                  message: str, *, title: str = "List feedback needs attention", no: bool = False,
                  studio: review_actions.StudioNoticeDelivery | None = None,
                  lock_busy: bool = False) -> tuple[str, set[staff.StaffId]]:
    source = list_records.folder(keeper) / f"{item.id}.md"
    missed = {failure.recipient: failure for failure in failures}
    targets = (tuple(owner.id for owner in alert_showrunners(item, members) if owner.id not in missed)
               if no else delivery_alert_targets(keeper, item, members, failures))

    def alert(failure: change_page.DeliveryFailure, tries: int, attempt: str) -> bool:
        nonlocal targets
        if studio:
            row = f"{item.id}/Studio/{studio.request}"
            page = change_page.ReviewPage(source, source.parent, (row,), "")
            saved = change_page.MessageDelivery(page, row, recipients, message, attempt)
            owner = None if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
            try:
                with file_lock.wait_limit(NOTICE_LOCK_SECONDS), unrouted_alert.limited_list_sends():
                    targets = studio.alert_status.alert_studio_failure(saved, [failure], tries, item_owner=owner, title=title)
            except file_lock.LockWaitExpired:
                return False
            return bool(targets)
        with unrouted_alert.limited_list_sends():
            return change_page.alert_delivery_failures([failure], tries, source=source, row=item.id, message=message,
                recipients=targets, attempt=attempt, title=title, allow_failed_recipient=not no)

    reached = ""
    no_new_name: set[staff.StaffId] = set()
    stopped = {failure.recipient for failure in failures
               if isinstance(failure, change_page.UnconfirmedDelivery) and failure.stopped
               and isinstance(failure.recipient, str)}
    states: message_send.KeyStates = {}
    rows: list[message_send.QueuedMessage] = []
    deadline = time.monotonic() + NOTICE_LOCK_SECONDS
    skip_stops = False
    if stopped:
        try:
            try:
                if not lock_busy:
                    with review_hold.limit_message_wait(deadline), message_send.locked():
                        states = message_send.read_key_states(require_readable=True)
                        rows = notice_alerts.active_rows()
            except review_hold.MessageStateBusy:
                lock_busy = True
            if lock_busy:
                # Each save replaces the whole file, so a read without the lock gets complete states.
                states = message_send.read_key_states(require_readable=True)
        except (OSError, ValueError) as error:
            print(f"List notice {key}: {error}", file=sys.stderr)
            skip_stops = True
    for person in recipients:
        try:
            evidence = notice_alerts.NO_STOP
            busy = lock_busy
            if person in stopped:
                if skip_stops:
                    continue
                row = members.by_id(person)
                session = str(row.current_session) if row else ""
                try:
                    if not busy:
                        with review_hold.limit_message_wait(deadline):
                            evidence = notice_alerts.stop_evidence(key, person, session, states, rows)
                except review_hold.DirectorReleaseLockBusy:
                    busy = True
                if busy:
                    evidence = notice_alerts.busy_evidence(key, person, session, states)
                if not evidence.sender_alerted and evidence.path in (notice_alerts.DeliveryPath.QUEUE, notice_alerts.DeliveryPath.GROUP):
                    no_new_name.add(person)
            accepted, stops = notice_alerts.apply(key, person, members, missed.get(person), alert, evidence=evidence)
            if evidence.reserved and not evidence.sender_alerted and stops < message_send.delivery_copy_limit():
                no_new_name.add(person)
            if busy and person in stopped and stops == message_send.delivery_copy_limit():
                print(f"List notice {key} for {person}: a lock was busy at check {stops} without a delivery.", file=sys.stderr)
            if accepted:
                reached = missing_names(targets, members)
        except (OSError, ValueError) as error:
            print(f"List notice {key} for {person}: {error}", file=sys.stderr)
    return reached, no_new_name


def send_start_notice(owner: staff.StaffId, words: str, key: str
                      ) -> the_list.AssignmentDelivery | the_list.PendingAssignment | the_list.AssignmentFailure:
    members = staff.snapshot()
    notice_alerts.start_group(key, owner, members)
    with unrouted_alert.limited_list_sends():
        failures = change_page.send_once(the_list.list_sender_name(members), (owner,), words, key=key, confirm=True)
    if not failures:
        return the_list.AssignmentDelivery.ACCEPTED
    if isinstance(failures[0], change_page.UnconfirmedDelivery):
        return the_list.PendingAssignment(failures[0].stopped, failures[0].not_arrived)
    return the_list.AssignmentFailure(failures[0].error)


def start_notice_result(keeper: staff.StaffId, item: list_records.ListItem, saved: list_records.PageFeedback,
                        owner: staff.StaffId, result: the_list.PendingAssignment | the_list.AssignmentFailure | the_list.AssignmentDelivery,
                        members: staff.StaffSnapshot) -> list_records.PageFeedback:
    failures: list[change_page.DeliveryFailure] = []
    if isinstance(result, the_list.PendingAssignment):
        failures.append(change_page.UnconfirmedDelivery(owner, "", stopped=result.stopped, not_arrived=result.not_arrived,
                                                         held=not result.stopped))
    elif isinstance(result, the_list.AssignmentFailure):
        failures.append(change_page.DeliveryFailure(owner, result.reason))
    _, no_new_name = apply_notices(keeper, item, members, saved.request, (owner,), failures, saved.words)
    missing = missing_recipients((owner,), saved.failed_recipients, failures, no_new_name)
    saved = saved.with_failures(missing, members)
    return saved if failures else replace(saved, state="sent", failed_recipients=())


def deliver_studio_notice(keeper: staff.StaffId, identity: str, request: str) -> None:
    status = change_page.DeliveryStatus(review_link.review_root())
    deliver(review_actions.StudioNoticeDelivery(keeper, identity, request, status))


def deliver_scheduled_assignee_copy(keeper: staff.StaffId, identity: str,
                                    draft: new_item_dialog.ScheduledDraftId) -> change_page.DeliveryOutcome:
    """Send the copy saved with the Scheduled item."""
    notice = the_list.feedback_requests(list_records.load(keeper, identity)).get(draft.value)
    if notice is None or notice.action != "scheduled-assignee" or notice.state == "sent":
        return change_page.DeliveryConfirmed()
    return deliver_with_outcome(ListFeedbackDelivery(keeper, identity, draft.value))


def forward_to_producer(producer: staff.StaffId, text: str, key: str, members: staff.StaffSnapshot,
                        recipients: tuple[staff.StaffId, ...], failures: list[change_page.DeliveryFailure], *,
                        confirmed: tuple[staff.StaffId, ...] = (), names: Iterable[tuple[staff.StaffId, str]] = ()
                        ) -> tuple[list[change_page.DeliveryFailure], tuple[staff.StaffId, ...]]:
    """Send nate's words to the item's producer when a recipient left the staff. Return the failures that remain.

    The name of the person who left stays until the producer has the words.
    """
    if members.completeness is not staff.StaffCompleteness.COMPLETE:
        # A person that this read missed can still be on the staff.
        return failures, ()
    left = tuple(failure.recipient for failure in failures
                 if isinstance(failure.recipient, str) and failure.recipient not in members.rows_by_id)
    if not left or producer not in members.rows_by_id:
        return failures, ()
    if producer in recipients:
        missed = next((failure for failure in failures if failure.recipient == producer), None)
    elif producer in confirmed:
        missed = None
    else:
        note = f"Left the staff: {missing_names(left, members, names)}. You are the producer of this item, so this message comes to you."
        with unrouted_alert.saved_list_status((producer,), ()):
            missed = next(iter(send_to_recipients((producer,), text + "\n\n" + note, key, members)), None)
    if missed is None:
        return [failure for failure in failures if failure.recipient not in left], left
    if not isinstance(missed, change_page.UnconfirmedDelivery) or missed.stopped:
        # The alert must not go to a producer who gets no message.
        return failures if missed in failures else [missed, *failures], ()
    waiting = missed.not_arrived or "The producer does not have the words yet."
    return [change_page.UnconfirmedDelivery(failure.recipient, missed.error, held=True, not_arrived=waiting)
            if failure.recipient in left else failure for failure in failures], ()


def deliver_with_outcome(submission: ListActionSubmission, *, retry_words: bool = False,
                         wait: bool = False) -> change_page.DeliveryOutcome:
    """Send a saved notice. With `wait`, a call for one notice that another thread sends returns after that send ends."""
    if isinstance(submission, PlanApprovalDelivery):
        first: change_page.DeliveryOutcome = change_page.DeliveryConfirmed()
        for notice in submission.notices:
            try:
                sent = deliver_with_outcome(notice)
            except (OSError, ValueError) as error:
                print(f"review-links Plan notice {notice.identity}: {error}", file=sys.stderr)
                sent = change_page.DeliveryUnconfirmed()
            if isinstance(first, change_page.DeliveryConfirmed):
                first = sent
        return first
    if isinstance(submission, RefusedPriorityWords):
        return change_page.DeliveryUnconfirmed()
    if isinstance(submission, PriorityWithStart):
        _ = deliver_with_outcome(submission.start_notice)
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

    def send(item: list_records.ListItem, feedback: list_records.PageFeedback) -> list_records.PageFeedback:
        nonlocal outcome, attempted
        heading = {list_records.ReportVerdict.NOT_FIXED: "Not fixed",
                   "tell": "nate's words"}.get(feedback.action)
        message = feedback.words
        if heading is not None:
            message = f"{feedback.origin}: {heading} for item {item.number}" + (f"\n{message}" if message else "")
        source = list_records.folder(delivery.keeper) / f"{item.id}.md"
        key = feedback_key(source, item, feedback)
        recipients = feedback.remaining_recipients(delivery.keeper)
        attempted = True
        members = staff.snapshot()
        previous = feedback.failed_recipients
        failures: list[change_page.DeliveryFailure] = []
        with unrouted_alert.saved_list_status(recipients, previous):
            if feedback.typed_words:
                for person in recipients:
                    note = the_list.choice_feedback_note(item, delivery.keeper, person, feedback.choice_ids)
                    text = message + "\n\n" + note if note else message
                    failures.extend(send_to_recipients((person,), text, key, members))
            else:
                failures = send_to_recipients(recipients, message, key, members)
        forwarded: tuple[staff.StaffId, ...] = ()
        if feedback.goes_to_producer:
            note = the_list.choice_feedback_note(item, delivery.keeper, item.producer, feedback.choice_ids)
            failures, forwarded = forward_to_producer(item.producer, message + "\n\n" + note if note else message, key, members,
                                                      recipients, failures, confirmed=feedback.confirmed_recipients,
                                                      names=feedback.recipient_names)
        unresolved = {failure.recipient for failure in failures}
        confirmed_now = tuple(person for person in recipients if person not in unresolved and person not in forwarded)
        if forwarded and item.producer not in (*recipients, *feedback.confirmed_recipients):
            confirmed_now += (item.producer,)
        no = feedback.action == "go-no"
        studio = delivery if isinstance(delivery, review_actions.StudioNoticeDelivery) and not feedback.typed_words else None
        reached, no_new_name = apply_notices(delivery.keeper, item, members, key, recipients, failures, message, no=no,
                                title="List No needs attention" if no else "List feedback needs attention", studio=studio)
        missing = missing_recipients(recipients, previous, failures, no_new_name)
        feedback = replace(feedback.with_failures(missing, members),
                           confirmed_recipients=feedback.confirmed_recipients + confirmed_now)
        failed = [failure for failure in failures if not isinstance(failure, change_page.UnconfirmedDelivery)]
        if failed:
            report_error = (isinstance(delivery, RepairFeedbackDelivery)
                            or feedback.action == "action-words" and not feedback.choice_ids)
            reason = (missing_names(missing, members, feedback.recipient_names)
                      if feedback.typed_words and not report_error else failed[-1].error)
            outcome = change_page.FailedDelivery(feedback.request, source, item.id, reason)
            return replace(feedback, state="alerted", alerted_to=reached) if reached else feedback
        if failures:
            if feedback.typed_words:
                if missing:
                    outcome = change_page.FailedDelivery(feedback.request, source, item.id,
                                                         missing_names(missing, members, feedback.recipient_names))
                return replace(feedback, state="pending", action_words_unconfirmed=feedback.carries_action_words and not missing)
            if studio and feedback.state == "alerted":
                outcome = change_page.FailedDelivery(feedback.request, source, item.id, "The owner did not receive the Studio notice.")
            return replace(feedback, state="pending") if confirmed_now or unresolved.difference(missing) else feedback
        if studio:
            row = f"{item.id}/Studio/{feedback.request}"
            page = change_page.ReviewPage(source, source.parent, (row,), "")
            status = studio.alert_status
            if status.closeout_path(page, row).exists():
                saved = change_page.MessageDelivery(page, row, recipients, message, feedback.request)
                try:
                    with file_lock.wait_limit(NOTICE_LOCK_SECONDS), status.locked():
                        status.record_result_locked(saved, change_page.NO_FAILED_DELIVERY)
                except file_lock.LockWaitExpired:
                    # The next check closes the alert. It sends no second copy to a confirmed recipient.
                    return replace(feedback, state="pending")
        outcome = change_page.DeliveryConfirmed()
        return replace(feedback, state="sent", alerted_to="", action_words_unconfirmed=False)

    the_list.deliver_feedback(delivery.keeper, delivery.identity, delivery.request, send, retry_words=retry_words,
                              wait=wait or unrouted_alert.retry_requested())
    if not attempted:
        item = list_records.load(delivery.keeper, delivery.identity)
        feedback = the_list.feedback_requests(item).get(delivery.request)
        if feedback is not None and feedback.typed_words:
            return words_delivery_status(delivery)
        if feedback is not None and (
                feedback.action in ("go-no", "action-words", "not-applied", "moved-form", "scheduled-assignee", list_records.ReportVerdict.NOT_FIXED)
                or feedback.studio_save_notice
                or feedback.carries_action_words):
            if feedback.state == "sent" and not feedback.action_words_unconfirmed:
                return change_page.DeliveryConfirmed()
            if feedback.state == "alerted" and (feedback.action is list_records.ReportVerdict.NOT_FIXED or feedback.studio_save_notice):
                source = list_records.folder(delivery.keeper) / f"{item.id}.md"
                return change_page.FailedDelivery(feedback.request, source, item.id,
                                                  "The owner or producer did not receive Not fixed.")
    return outcome


def _signed_go(root: Path, body: str, *, token_checked: bool = False) -> tuple[staff.StaffId, str, str, str, str, str]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    required = {"keeper", "id", "ask", "token", "page"}
    if not required <= fields.keys() <= required | {"words", "delivery-mode", "delivery", "answer", "seen_update", "change_read"} or any(len(values) != 1 for values in fields.values()):
        raise question_record.AnswerRefused("use the Go button on this page")
    keeper = staff.StaffId(fields["keeper"][0])
    identity, ask_id = fields["id"][0], fields["ask"][0]
    if re.fullmatch(r"L[1-9]\d*", identity) is None or list_records.ASK_ID.fullmatch(ask_id) is None:
        raise question_record.AnswerRefused("the Go does not match this page")
    if not token_checked:
        _check_token(root, keeper, identity, go_ledger.token_prefix(ask_id), fields["token"][0])
    if "seen_update" in fields and re.fullmatch(r"[a-f0-9]{64}", fields["seen_update"][0]) is None:
        raise question_record.AnswerRefused("use the Go button on this page")
    if "answer" in fields and not fields["answer"][0].strip():
        raise question_record.AnswerRefused("Select an answer to this question.")
    _ = _shown_with_go(body)
    words = new_item_dialog.optional_feedback(fields.get("words", [""])[0])
    return keeper, identity, ask_id, fields["page"][0], words, fields.get("answer", [""])[0]


def _shown_with_go(body: str) -> tuple[list_records.UnreadUpdate | list_records.NoUnreadUpdate, ShownReplyRead]:
    """Read the unread update and the linked replies that the page showed with a Go."""
    fields = parse_qs(body)
    seen = fields.get("seen_update")
    return (list_records.UnreadUpdate(seen[0]) if seen else list_records.NoUnreadUpdate.ABSENT,
            parse_reply_read(fields.get("change_read", [""])[0]))


def check_go(root: Path, body: str) -> None:
    """Check a Go or No form before the server stores it."""
    _ = _signed_go(root, body)


class GoSavedUnsent(OSError):
    """The List holds the Go. The server retries delivery at startup and each minute."""


def _remove_unheld_go(ledger: Path, keeper: staff.StaffId, identity: str, go_id: str) -> bool | None:
    """Remove the ledger record only when a read of the item shows that no ask holds this go id.

    Return True when the record is removed and False when an ask holds the go id.
    Return None when the read fails: the record stays, and `check` and `deliver_go` need a closed ask with this go id.
    The caller holds the ledger lock, so no Go click is between its record and its List save.
    """
    try:
        item = list_records.load(keeper, identity)
    except (OSError, ValueError) as error:
        print(f"review-links List Go {identity}: the ledger record stays; the read failed: {error}", file=sys.stderr)
        return None
    if any(ask.go_id == go_id for ask in item.asks):
        return False
    go_ledger.remove(ledger, go_id)
    return True


def save_go(root: Path, ledger: Path, body: str, client: str, *, go_id: str = "", token_checked: bool = False,
            review_records: ImmediateReviewRecords = LinkedReviewRead.FROM_DISK) -> tuple[str, SavedActionState | None]:
    """Close the ask. Reuse the delivery ID when nate repeats an answer."""
    keeper, identity, ask_id, page, words, answer = _signed_go(root, body, token_checked=token_checked)
    seen, shown_read = _shown_with_go(body)
    with go_ledger.locked(ledger):
        item = list_records.load(keeper, identity)
        shown = item if isinstance(shown_read.cutoff, datetime) and the_list.unread_update(item) == seen else None
        saved = next((ask for ask in item.asks if ask.ask_id == ask_id), None)
        if saved and isinstance(saved.details, list_records.ChoiceDetails):
            if saved.withdrawn:
                raise the_list.ActionChanged("This question changed. Your answer was not sent.")
            if isinstance(saved.status, list_records.ChoiceAnswered) and answer != saved.status.answer:
                raise the_list.ActionChanged(f"You already answered {saved.status.answer}.")
            if answer not in saved.details.answers:
                raise question_record.AnswerRefused("Select an answer to this question.")
        elif answer:
            raise question_record.AnswerRefused("Only a choice takes an answer.")
        previous = saved.go_id if saved else ""
        if previous:
            # A press after a reload has another request ID, so the words alone show that it repeats the Go.
            entry = go_ledger.read(ledger, previous)
            if (words or not answer) and entry.get("feedback", "") != words:
                raise the_list.ActionChanged("Retry with the words saved for this ask." if words else "This ask is no longer open.")
        else:
            members = staff.snapshot()
            ask = next((ask for ask in the_list.answerable_asks(item, members) if ask.ask_id == ask_id), None)
            target = members.by_id(ask.target) if ask is not None else None
            if ask is None or target is None:
                raise the_list.ActionChanged("This ask is no longer open.")
            try:
                copy = None if answer else duty_alert.recipient(staff.Duty.GO_COPIES, members)
            except (OSError, ValueError) as error:
                detail = " ".join(str(error).splitlines())
                print(f"review-links List Go {identity}: cannot route {staff.Duty.GO_COPIES}: {detail}", file=sys.stderr)
                copy = None
            recipients = choice_recipients(item, ask.target) if answer else (target.id,)
            if copy is not None and copy.staff_id != target.id:
                recipients += (copy.staff_id,)
            copy_fallback = copy.staff_id if copy is not None and copy.missing_duty else None
            entry = go_ledger.record(ledger, ask=ask, item=f"{keeper}/{identity}", recipients=recipients, client=client,
                                     page=page, moment=the_list.now(), feedback=words,
                                     target_name=target.name,
                                     names={row.id: row.name for row in map(members.by_id, recipients) if row is not None},
                                     copy_fallback=copy_fallback, go_id=go_id)
            try:
                item = the_list.give_go(keeper, identity, ask_id, entry["go_id"], source="nate", answer=answer, seen=seen).item
            except the_list.SavedReadFailed as error:
                raise GoSavedUnsent(str(error)) from error
            except BaseException as error:
                if _remove_unheld_go(ledger, keeper, identity, entry["go_id"]) is False:
                    raise GoSavedUnsent(str(error)) from error
                raise
    if not previous:
        unapplied_saves.clear(ledger, keeper, identity, ask_id)
    # A repeat also reads, because the server can stop between the save of the Go and the read.
    read = _mark_read_after_action(root, keeper, identity, shown, shown_read) if isinstance(shown_read.cutoff, datetime) else None
    if isinstance(read, list_records.ListItem):
        item = read
    try:
        state = action_state(keeper, item, review_records=review_records, include_detail=True,
                             top_priority=TopPriority.SHOWN)
        if read is StoppedAnswerRead.FAILED:
            state["answer_unread"] = True
    except Exception as error:
        print(f"review-links List Go {identity}: {error}", file=sys.stderr)
        state = None
    return entry["go_id"], state


class GoNo(NamedTuple):
    """Hold a Go request that nate closed with No."""

    keeper: staff.StaffId
    item: list_records.ListItem
    ask: list_records.Ask


def save_go_no(root: Path, body: str, *, replay: bool = False, token_checked: bool = False) -> GoNo:
    """Close an open Go request when nate presses No in the Studio Go box."""
    keeper, identity, ask_id, _, _, answer = _signed_go(root, body, token_checked=token_checked)
    if answer:
        raise question_record.AnswerRefused("Only a choice takes an answer.")
    item = list_records.load(keeper, identity)
    if replay:
        for ask in item.asks:
            if ask.ask_id == ask_id and isinstance(ask.status, list_records.GoClosedNo):
                return GoNo(keeper, item, ask)
    if not any(ask.ask_id == ask_id and ask.kind is list_records.AskKind.GO
               for ask in the_list.answerable_asks(item, staff.snapshot())):
        raise the_list.ActionChanged("This request is no longer open.")
    closed = the_list.close_go_no(keeper, identity, ask_id, source="nate", seen=_shown_with_go(body)[0])
    unapplied_saves.clear(root, keeper, identity, ask_id)
    return GoNo(keeper, item, closed)


NO_DELIVERY_UNCONFIRMED = "The sender has not confirmed delivery."
NO_NOT_RECEIVED = "The team did not receive No."


def deliver_go_no(closed: GoNo) -> str:
    """Tell the team of a Go request that nate pressed No, so that it drops the step."""
    keeper, item, ask = closed
    # The timer can have this send already. The page must not read the record before that send ends.
    result = deliver_with_outcome(ListFeedbackDelivery(keeper, item.id, ask.ask_id + "-no"), wait=True)
    if isinstance(result, change_page.FailedDelivery):
        print(f"review-links List No {item.id}: not sent to the team", file=sys.stderr)
        return NO_NOT_RECEIVED
    return NO_DELIVERY_UNCONFIRMED if isinstance(result, change_page.DeliveryUnconfirmed) else ""


def go_no_status(root: Path, body: str, *, token_checked: bool = False) -> change_page.DeliveryOutcome:
    """Read the delivery of a saved No."""
    keeper, identity, ask_id, _, _, _ = _signed_go(root, body, token_checked=token_checked)
    return words_delivery_status(ListFeedbackDelivery(keeper, identity, ask_id + "-no"))


def saved_go(root: Path, ledger: Path, body: str, *, token_checked: bool = False) -> str:
    """Resolve a signed delivery request for a Go that already saved."""
    keeper, identity, ask_id, _, words, answer = _signed_go(root, body, token_checked=token_checked)
    item = list_records.load(keeper, identity)
    saved = next((ask for ask in item.asks if ask.ask_id == ask_id), None)
    if answer and (not saved or not isinstance(saved.status, list_records.ChoiceAnswered) or answer != saved.status.answer):
        raise question_record.AnswerRefused("The answer does not match.")
    go_id = saved.go_id if saved else ""
    if not go_id or go_ledger.read(ledger, go_id).get("feedback", "") != words:
        raise question_record.AnswerRefused("No saved Go with these words was found.")
    return go_id


def lost_go_words(root: Path, ledger: Path, body: str, *, token_checked: bool = False) -> bool:
    """Tell if a status or retry request names a Go whose record is lost. The page then sends its words again."""
    _, ask = _lost_go(root, body, needs_words=False, token_checked=token_checked)
    return go_lost(ledger, ask)


def lost_go_note(root: Path, ledger: Path, body: str) -> unapplied_saves.Note | unapplied_saves.NoNote:
    """Find the note for the words of a lost Go. The same words of one Go always have the same note.

    A receipt only reads a note that a checked request saved, so it needs no token check.
    """
    return unapplied_saves.find(ledger, _lost_go(root, body, token_checked=True)[0])


def _lost_go(root: Path, body: str, *, needs_words: bool = True, token_checked: bool = False) -> tuple[str, list_records.Ask]:
    keeper, identity, ask_id, _, words, answer = _signed_go(root, body, token_checked=token_checked)
    ask = next((ask for ask in list_records.load(keeper, identity).asks if ask.ask_id == ask_id), None)
    if ask is None or not ask.go_id or needs_words and not words:
        raise question_record.AnswerRefused("No saved Go with these words was found.")
    if answer != (ask.status.answer if isinstance(ask.status, list_records.ChoiceAnswered) else ""):
        raise question_record.AnswerRefused("The answer does not match.")
    return hashlib.sha256(f"lost-go:{ask.go_id}:{words}".encode()).hexdigest()[:24], ask


def keep_lost_go_words(root: Path, ledger: Path, body: str, *, token_checked: bool = False) -> unapplied_saves.Note:
    """Keep the words of a Go whose record is gone for the item's producer. They never count as a Go."""
    hold, ask = _lost_go(root, body, token_checked=token_checked)
    try:
        _ = go_ledger.read(ledger, ask.go_id)
    except FileNotFoundError as error:
        if not go_record_gone(ledger, error):
            raise
    else:
        raise question_record.AnswerRefused("The server has the record of this Go.")
    fields = parse_qs(body, keep_blank_values=True)
    closed = the_list.now() if isinstance(ask.status, list_records.AskOpen) else ask.status.closed
    reason = unapplied_saves.LOST_GO_REASON if ask.state is list_records.GoState.GIVEN else unapplied_saves.LOST_WORDS_REASON
    reason = unapplied_saves.LOST_ANSWER_REASONS.get(ask.kind, reason)
    return unapplied_saves.keep(ledger, fields, hold, unapplied_saves.button_name(go_ledger.GO_PATH, fields), reason, closed)


def unsent_go_note(root: Path, ledger: Path, body: str) -> unapplied_saves.Note | unapplied_saves.NoNote:
    """Find the note for words that no saved Go has. The same words of one ask and one answer always have the same note.

    A receipt only reads a note that a checked request saved, so it needs no token check.
    """
    return unapplied_saves.find(ledger, _unsent_go(root, body, token_checked=True))


def _unsent_go(root: Path, body: str, *, token_checked: bool = False) -> str:
    keeper, identity, ask_id, _, words, answer = _signed_go(root, body, token_checked=token_checked)
    if not words:
        raise question_record.AnswerRefused("This form has no words.")
    return hashlib.sha256("\n".join(("unsent-go", keeper, identity, ask_id, answer, words)).encode()).hexdigest()[:24]


def keep_unsent_go_words(root: Path, ledger: Path, body: str, held: Iterable[bytes], *, token_checked: bool = False
                         ) -> unapplied_saves.Note:
    """Keep the words that no saved Go has for the item's producer, because the card has no field for them. They never count as a Go."""
    hold = _unsent_go(root, body, token_checked=token_checked)
    previous = unapplied_saves.find(ledger, hold)
    if isinstance(previous, unapplied_saves.Note):
        return previous
    fields = parse_qs(body, keep_blank_values=True)
    action = unapplied_saves.button_name(go_ledger.GO_PATH, fields)
    kind = "answer" if "answer" in fields else "approval" if action == "Approved" else "Go"
    stored = stored_goes(held, ("", "lost"))
    # A Go that arrives now waits for the note, so its words never go to the producer as unsent.
    with go_ledger.locked(ledger):
        state = _go_words_state(root, ledger, body, stored, token_checked=token_checked)
        if state not in ("other", "unsaved"):
            raise question_record.AnswerRefused("The server has a record of this Go.")
        reason = unapplied_saves.OTHER_WORDS_REASONS[kind] if state == "other" else unapplied_saves.UNSAVED_REASON
        asks = list_records.load(staff.StaffId(fields["keeper"][0]), fields["id"][0]).asks
        ask = next((ask for ask in asks if ask.ask_id == fields["ask"][0]), None)
        # The time of the press is unknown. With the time of its ask, a later answer removes the note.
        time = the_list.now() if ask is None else ask.opened if isinstance(ask.status, list_records.AskOpen) else ask.status.closed
        return unapplied_saves.keep(ledger, fields, hold, action, reason, time)


def pending_go_recipients(entry: go_ledger.GoRecord) -> tuple[staff.StaffId, ...]:
    return tuple(staff.StaffId(person) for person, sent in entry["sent"].items()
                 if not sent or person in entry.get("words_unconfirmed", ()))


def go_recipient_names(entry: go_ledger.GoRecord) -> dict[staff.StaffId, str]:
    """Return the name that each recipient had when nate pressed Go. An older record holds only the name of the target."""
    names = {staff.StaffId(person): name for person, name in entry.get("names", {}).items()}
    return {staff.StaffId(entry["target"]): entry.get("target_name", staff.NAME_UNAVAILABLE)} | names


def reported_recipients(entry: go_ledger.GoRecord, members: staff.StaffSnapshot) -> str:
    pending = (person for person in pending_go_recipients(entry) if entry["reported"].get(person))
    return missing_names(pending, members, go_recipient_names(entry).items())


def go_words_status(ledger: Path, go_id: str) -> change_page.DeliveryOutcome:
    entry = go_ledger.read(ledger, go_id)
    if not pending_go_recipients(entry):
        return change_page.DeliveryConfirmed()
    if missed := reported_recipients(entry, staff.snapshot()):
        found = go_ledger.closed_ask(entry, for_delivery=True)
        label = "answer" if found and found[2].kind is list_records.AskKind.CHOICE else "Go"
        return change_page.FailedDelivery(go_id, ledger, entry["item"], f"The {label} did not reach {missed}.")
    return change_page.DeliveryUnconfirmed()


def deliver_go(ledger: Path, go_id: str, *, retry_words: bool = False,
               timer_check: bool = False) -> change_page.DeliveryOutcome:
    """Serialize delivery of one Go across browser retries, startup and timer recovery.

    A press waits until the other send ends, so its result is the result of that send.
    """
    with go_ledger.delivery_lock(ledger, go_id, wait_seconds=NOTICE_LOCK_SECONDS if timer_check else None) as lock:
        if lock is not file_lock.LockResult.BUSY:
            return _deliver_go(ledger, go_id, retry_words=retry_words)
    return _count_busy_go(ledger, go_id)


def _go_alert_title(ask: list_records.Ask) -> str:
    return "List answer needs attention" if ask.kind is list_records.AskKind.CHOICE else "List Go needs attention"


def _go_next_step(item: list_records.ListItem, keeper: staff.StaffId, go_id: str,
                  retrying: Collection[str]) -> tuple[list_records.PageFeedback | None, staff.StaffId | None]:
    """Return the next-step notice of a Go and the person who gets it together with the Go."""
    notice = the_list.feedback_requests(item).get(the_list.go_next_step_request(go_id))
    producer = None if notice is None else notice.recipient_id(keeper)
    return notice, producer if notice is not None and (notice.state == "pending" or producer in retrying) else None


def _go_text(person: str, message: str, next_step: str, entry: go_ledger.GoRecord) -> str:
    """Join the words that one person gets for a Go."""
    text = message + "\n" + next_step if next_step else message
    return (duty_alert.Recipient(staff.StaffId(person), staff.Duty.GO_COPIES).message(text)
            if person == entry.get("copy_fallback") else text)


def _count_busy_go(ledger: Path, go_id: str) -> change_page.DeliveryOutcome:
    """Another send holds this Go. The check counts as a stop for each recipient, so the Go is never silent."""
    entry = go_ledger.read(ledger, go_id)
    found = go_ledger.closed_ask(entry, for_delivery=True)
    if found is None:
        return change_page.DeliveryUnconfirmed()
    keeper, item, ask = found
    members = staff.snapshot()
    recipients = pending_go_recipients(entry)
    target = members.by_id(ask.target)
    source = list_records.folder(keeper) / f"{item.id}.md"
    failures: list[change_page.DeliveryFailure] = [change_page.UnconfirmedDelivery(person, "The Go lock is busy.", stopped=True)
                                                   for person in recipients]
    key = change_page.review_delivery_key(source, item.id, go_id)
    message = go_ledger.message(item, ask, entry, target.name if target is not None else ask.target)
    notice, with_next_step = _go_next_step(item, keeper, go_id, entry.get("words_unconfirmed", ()))
    no_new_name: set[staff.StaffId] = set()
    for person in recipients:
        next_step = notice.words if notice is not None and person == with_next_step else ""
        _, waiting = apply_notices(keeper, item, members, key, (person,), failures, _go_text(person, message, next_step, entry),
                                   title=_go_alert_title(ask), lock_busy=True)
        no_new_name.update(waiting)
    failures = [failure for failure in failures if failure.recipient not in no_new_name or entry["reported"].get(str(failure.recipient))]
    if not failures:
        return change_page.DeliveryUnconfirmed(needs_staff_receipt=True)
    return _report_go_failures(ledger, go_id, entry, (keeper, item, ask), recipients, failures, members)


def _log_missed_go(ledger: Path, entry: go_ledger.GoRecord, keeper: staff.StaffId, identity: str,
                   people: Iterable[staff.StaffId]) -> None:
    """Add one log line for each person whom this Go did not report before."""
    missed = tuple(person for person in people if not entry["reported"].get(person))
    for person in missed:
        _ = the_list.log_go_not_delivered(keeper, identity, entry["go_id"], person)
    if missed:
        go_ledger.mark_reported(ledger, entry["go_id"], missed)


def _report_go_failures(ledger: Path, go_id: str, entry: go_ledger.GoRecord,
                        found: tuple[staff.StaffId, list_records.ListItem, list_records.Ask],
                        recipients: tuple[staff.StaffId, ...], failures: list[change_page.DeliveryFailure],
                        members: staff.StaffSnapshot) -> change_page.FailedDelivery:
    """Report each failed recipient to nate once per Go."""
    keeper, item, ask = found
    reason = failures[-1].error
    if ask.kind is list_records.AskKind.CHOICE:
        missed_people = (failure.recipient for failure in failures if isinstance(failure.recipient, str))
        reason = missing_names(missed_people, members, go_recipient_names(entry).items()) + ": " + reason
    _log_missed_go(ledger, entry, keeper, item.id, (staff.StaffId(failure.recipient) for failure in failures
                                                   if isinstance(failure.recipient, str) and failure.recipient in recipients))
    return change_page.FailedDelivery(go_id, list_records.folder(keeper) / f"{item.id}.md", item.id, reason)


def _deliver_go(ledger: Path, go_id: str, *, retry_words: bool) -> change_page.DeliveryOutcome:
    """Send the Go to each unsent recipient through the List Tell sender and keep the result in the ledger.

    When the Go moved the item to Working, the producer gets one message with the next step.
    A producer that is a Go recipient gets the Go and the next step together; another producer gets the next step alone.
    A failed send alerts the item's showrunners and adds a "Go not delivered" log line for nate, once per recipient.
    When the target left the staff, the item's producer gets one more message that says so. The producer cannot use that Go.
    When only a copy reader left, the producer gets nate's words.
    """
    entry = go_ledger.read(ledger, go_id)
    found = go_ledger.closed_ask(entry, for_delivery=True)
    pending = tuple(staff.StaffId(recipient) for recipient, sent in entry["sent"].items() if not sent)
    words_unconfirmed = entry.get("words_unconfirmed", ())
    retrying_words = tuple(staff.StaffId(recipient) for recipient in words_unconfirmed) if retry_words else ()
    recipients = pending_go_recipients(entry) if retry_words else pending
    if found is None:
        return change_page.DeliveryUnconfirmed()
    if not recipients:
        return change_page.DeliveryUnconfirmed() if words_unconfirmed else change_page.DeliveryConfirmed()
    keeper, item, ask = found
    members = staff.snapshot()
    target = members.by_id(ask.target)
    message = go_ledger.message(item, ask, entry, target.name if target is not None else ask.target)
    source = list_records.folder(keeper) / f"{item.id}.md"
    key = change_page.review_delivery_key(source, item.id, go_id)
    next_step = the_list.go_next_step_request(go_id)
    notice, with_next_step = _go_next_step(item, keeper, go_id, retrying_words)
    pending_words: set[staff.StaffId] = set()
    unconfirmed: set[staff.StaffId] = set()
    copy_fallback = entry.get("copy_fallback")
    failures: list[change_page.DeliveryFailure] = []
    sent: list[staff.StaffId] = []
    left: list[staff.StaffId] = []

    def forward(targets: tuple[staff.StaffId, ...], text: str, missed: list[change_page.DeliveryFailure]
                ) -> list[change_page.DeliveryFailure]:
        """Tell the producer that the target left the staff. When only a copy reader left, send nate's words."""
        names = go_recipient_names(entry).items()
        own = [failure for failure in missed if failure.recipient == ask.target]
        if own and ask.target not in members.rows_by_id:
            if ask.kind is not list_records.AskKind.CHOICE:
                text += f"\n\nOnly {entry.get('target_name', staff.NAME_UNAVAILABLE)} could use this Go. Open a new ask if the work still needs a Go."
            # The producer can have a copy of this Go, and that copy does not say that the target left.
            left_key = change_page.review_delivery_key(source, item.id, go_id, purpose="target-left")
            rest = [failure for failure in missed if failure.recipient != ask.target]
            own, gone = forward_to_producer(item.producer, text, left_key, members, (), own, names=names)
            if gone:
                # This message has nate's words, so it also covers each copy reader who left.
                gone += tuple(failure.recipient for failure in rest
                              if isinstance(failure.recipient, str) and failure.recipient not in members.rows_by_id)
                rest = [failure for failure in rest if failure.recipient not in gone]
            missed = own + rest
        elif entry.get("feedback"):
            known: list[change_page.DeliveryFailure] = []
            if item.producer in entry["sent"] and item.producer not in targets:
                # The producer gets the same words as a recipient of this Go.
                known = [failure for failure in failures if failure.recipient == item.producer]
                waits = {*unconfirmed, *pending_words, *(person for person in words_unconfirmed if person not in sent)}
                if not known and (item.producer in waits or item.producer not in sent and not entry["sent"][item.producer]):
                    known.append(change_page.UnconfirmedDelivery(item.producer, "", held=True))
                targets += (item.producer,)
            missed, gone = forward_to_producer(item.producer, text, key, members, targets, missed + known, names=names)
        else:
            return missed
        left.extend(gone)
        return missed

    def send_go(targets: tuple[staff.StaffId, ...], text: str) -> list[change_page.DeliveryFailure]:
        reported = tuple(person for person in targets if entry["reported"].get(person))
        with unrouted_alert.saved_list_status(targets, reported):
            missed = send_to_recipients(targets, text, key, members, confirm=ask.kind is list_records.AskKind.CHOICE,
                                        pending=pending_words)
        # A producer who gets no message gets no alert, so the alert route sees that failure too.
        missed = forward(targets, text, missed)
        pending_results = [change_page.UnconfirmedDelivery(person, "", held=True) for person in targets if person in pending_words]
        _, no_new_name = apply_notices(keeper, item, members, key, targets, missed + pending_results, text,
                                       title=_go_alert_title(ask))
        missed = [failure for failure in missed if failure.recipient in targets]
        unconfirmed.update(failure.recipient for failure in missed
                           if isinstance(failure, change_page.UnconfirmedDelivery) and isinstance(failure.recipient, str)
                           and not failure.not_arrived and failure.recipient not in reported
                           and (not failure.stopped or failure.recipient in no_new_name))
        return [failure for failure in missed if failure.recipient not in unconfirmed]

    def send_plain(targets: tuple[staff.StaffId, ...], text: str) -> None:
        missed = send_go(targets, text) if targets else []
        failures.extend(missed)
        failed = {failure.recipient for failure in missed}
        sent.extend(person for person in targets if person not in failed and person not in unconfirmed)

    plain = tuple(recipient for recipient in recipients if recipient != with_next_step)
    present = tuple(recipient for recipient in plain if recipient in members.rows_by_id)
    send_plain(tuple(recipient for recipient in present if recipient != copy_fallback), message)
    if copy_fallback is not None and copy_fallback in present:
        send_plain((staff.StaffId(copy_fallback),), _go_text(copy_fallback, message, "", entry))
    if with_next_step is not None and with_next_step in recipients:
        def send(_: list_records.ListItem, saved: list_records.PageFeedback) -> list_records.PageFeedback:
            missed = send_go((with_next_step,), _go_text(with_next_step, message, saved.words, entry))
            failures.extend(missed)
            if missed or with_next_step in unconfirmed:
                return saved
            sent.append(with_next_step)
            return replace(saved, state="sent")
        if notice is not None and notice.state == "sent":
            _ = send(item, notice)
        else:
            the_list.deliver_feedback(keeper, item.id, next_step, send)
    # The producer can be a recipient too, so the people who left come last.
    send_plain(tuple(recipient for recipient in plain if recipient not in members.rows_by_id), message)
    if sent or pending_words:
        go_ledger.mark_sent(ledger, go_id, sent, pending_words)
    if pending and with_next_step is not None and with_next_step not in entry["sent"]:
        deliver(ListFeedbackDelivery(keeper, item.id, next_step))
    if left and ask.kind is not list_records.AskKind.CHOICE:
        # The words arrived, but nobody can use the Go.
        _log_missed_go(ledger, entry, keeper, item.id, left)
    if failures:
        return _report_go_failures(ledger, go_id, entry, found, recipients, failures, members)
    if unconfirmed:
        return change_page.DeliveryUnconfirmed(needs_staff_receipt=True)
    if pending_words or not set((*pending, *words_unconfirmed)) <= set(sent):
        return change_page.DeliveryUnconfirmed()
    return change_page.DeliveryConfirmed()


class ListRecoveryStopped(Exception):
    """A List stop prevents the next item from starting."""


type ItemAdmission = Callable[[], AbstractContextManager[object]]


def recover_goes(ledger: Path, *, stopping: Callable[[], bool] = lambda: False,
                 admit: ItemAdmission = nullcontext) -> None:
    """Retry unsent Go messages and unconfirmed words. The next check retries a Go that another send holds.

    Remove each record whose item a read shows with no ask that holds its go id.
    """
    for go_id in go_ledger.unsent(ledger):
        if stopping():
            return
        try:
            with admit():
                with go_ledger.locked(ledger):
                    keeper, _, identity = go_ledger.read(ledger, go_id)["item"].partition("/")
                    if _remove_unheld_go(ledger, staff.StaffId(keeper), identity, go_id):
                        continue
                _ = deliver_go(ledger, go_id, retry_words=True, timer_check=True)
        except ListRecoveryStopped:
            raise
        except Exception as error:
            print(f"List Go recovery {go_id}: {error}", file=sys.stderr)


def _go_sends_notice(ledger: Path, keeper: staff.StaffId, feedback: list_records.PageFeedback) -> bool:
    """Find a Go's next-step notice that only the Go path sends: the Go record has its recipient unsent.

    The Go path sends that recipient the Go and the next step in one message.
    """
    go_id = list_records.next_step_go_id(feedback.request)
    if go_id is None:
        return False
    try:
        entry = go_ledger.read(ledger, go_id)
    except (OSError, ValueError):
        return False
    recipient = feedback.recipient_id(keeper)
    return entry["sent"].get(recipient) is False or recipient in entry.get("words_unconfirmed", ())


def feedback_waits(feedback: list_records.PageFeedback) -> bool:
    return feedback.can_deliver() and (feedback.state == "pending" or feedback.action_words_unconfirmed
                                       or feedback.state == "alerted" and feedback.retry_after_alert)


def _feedback_needs_preparation(feedback: list_records.PageFeedback) -> bool:
    priority = feedback.priority
    return isinstance(priority, list_records.PriorityWordsRequest) and priority.save is list_records.PriorityWordsSave.PREPARED


_reported_go_errors: set[Path] = set()


def clear_closed_alerts(ledger: Path) -> None:
    """Only remove files that existed before a complete read of the open notices."""
    folder = ledger / notice_alerts.FOLDER
    try:
        files = {path.name: path for path in folder.glob("*.json")}
        if not files:
            return
        errors: list[Path] = []
        for entry in _records_for_feedback_recovery(lambda path, _: errors.append(path)):
            item, keeper = entry.item, entry.keeper
            source = list_records.folder(keeper) / f"{item.id}.md"
            for note in the_list.feedback_requests(item).values():
                if not feedback_waits(note) or the_list.notice_replaced(item, note):
                    continue
                key = feedback_key(source, item, note)
                for person in note.remaining_recipients(keeper):
                    _ = files.pop(notice_alerts.filename(key, person), None)
        if errors:
            return
        goes = ledger / go_ledger.LEDGER_FOLDER
        for path in goes.iterdir() if goes.exists() else ():
            if path.suffix != ".json":
                continue
            try:
                record = go_ledger.read(ledger, path.stem)
            except Exception as error:
                if path not in _reported_go_errors:
                    _reported_go_errors.add(path)
                    print(f"List alert cleanup: {path}: {error}", file=sys.stderr)
                if isinstance(error, ValueError):
                    # No send uses a damaged record.
                    continue
                return
            owner, _, identity = record["item"].partition("/")
            source = list_records.folder(staff.StaffId(owner)) / f"{identity}.md"
            key = change_page.review_delivery_key(source, identity, record["go_id"])
            for person in pending_go_recipients(record):
                _ = files.pop(notice_alerts.filename(key, person), None)
        for path in files.values():
            path.unlink(missing_ok=True)
    except Exception as error:
        print(f"List alert cleanup: {error}", file=sys.stderr)


def _records_for_feedback_recovery(on_error: Callable[[Path, Exception], None] | None = None) -> list[ListRecord]:
    """Skip full reads when a current projection rules out feedback recovery."""
    def skip_finished(row: the_list.ListProjection) -> tuple[ListRecord, ...] | None:
        return () if row.studio.facts.get("feedback_recovery") is False else None

    groups = the_list.display_projected_list_records(
        skip_finished, lambda keeper, item, _: (ListRecord(keeper, item),), on_read_error=on_error)
    return sorted((entry for group in groups for entry in group), key=lambda entry: the_list.order(entry.item))


def recover_pending(ledger: Path, *, send_notice: Callable[[ListFeedbackDelivery], object] = deliver,
                    stopping: Callable[[], bool] = lambda: False,
                    held: Callable[[str], bool] = lambda _: False) -> None:
    """Restore questions and prepare priority words only at startup.

    `held` tells if the server still repeats the save of a request. That repeat applies its priority.
    """
    the_list.recover_found_answers()
    recover_notices(ledger, send_notice=send_notice, stopping=stopping, startup=True, held=held)


def _recover_questions(entry: ListRecord, status: change_page.DeliveryStatus, stopping: Callable[[], bool]) -> None:
    """Restore saved questions during startup recovery."""
    if entry.item.conversation is not None:
        for message in entry.item.conversation.messages:
            if stopping():
                return
            if message.local_question and message.intent is not None:
                try:
                    pending = list_question_delivery.claim_saved_question(entry.keeper, entry.item, message, status)
                    change_page.deliver(pending, status)
                except Exception as error:
                    print(f"List question recovery {entry.key}: {error}", file=sys.stderr)
    else:
        for receipt in the_list.open_questions_back(entry.item):
            if stopping():
                return
            try:
                change_page.deliver(_replay_ask(entry.keeper, entry.item, receipt, status), status)
            except Exception as error:
                print(f"List question recovery {entry.key}: {error}", file=sys.stderr)


def recover_notices(ledger: Path, *, send_notice: Callable[[ListFeedbackDelivery], object] = deliver,
                    stopping: Callable[[], bool] = lambda: False, startup: bool = False,
                    admit: ItemAdmission = nullcontext, held: Callable[[str], bool] = lambda _: False) -> None:
    """Retry saved notices at startup and on each timer run. `held` skips the priority words of a save that still repeats."""
    status = change_page.DeliveryStatus(ledger)
    try:
        entries = _records_for_feedback_recovery()
    except Exception as error:
        print(f"List feedback recovery: {error}", file=sys.stderr)
        return
    for entry in entries:
        if stopping():
            return
        try:
            if not startup and not any(feedback_waits(note) for note in the_list.feedback_requests(entry.item).values()):
                continue
            with admit():
                current = ListRecord(entry.keeper, list_records.load(entry.keeper, entry.item.id))
                if startup:
                    _recover_questions(current, status, stopping)
                _repeat_notices(ledger, current, status, send_notice, stopping, startup, held)
        except ListRecoveryStopped:
            raise
        except Exception as error:
            print(f"List feedback recovery {entry.key}: {error}", file=sys.stderr)


def _repeat_notices(ledger: Path, entry: ListRecord, status: change_page.DeliveryStatus,
                    send_notice: Callable[[ListFeedbackDelivery], object], stopping: Callable[[], bool],
                    startup: bool, held: Callable[[str], bool]) -> None:
    for feedback in the_list.feedback_requests(entry.item).values():
        if stopping():
            return
        try:
            if feedback.assignment_notice:
                if startup:
                    the_list.deliver_assignment(entry.keeper, entry.item.id, feedback, staff.snapshot())
                continue
            if feedback.action == "follower-start":
                with unrouted_alert.saved_list_status((feedback.recipient_id(entry.keeper),),
                                                       feedback.failed_recipients):
                    the_list.deliver_start_notice(entry.keeper, entry.item.id, feedback)
                continue
            if startup and _feedback_needs_preparation(feedback):
                request = feedback.request.removesuffix("-words")
                if held(request):
                    continue
                notice = the_list.recover_priority_words(entry.keeper, entry.item.id, request, wait=True)
                if not isinstance(notice, list_records.PageFeedback):
                    continue
                feedback = notice
            if feedback_waits(feedback) and not _go_sends_notice(ledger, entry.keeper, feedback):
                if feedback.action_words_unconfirmed:
                    _ = deliver_with_outcome(ListFeedbackDelivery(entry.keeper, entry.item.id, feedback.request), retry_words=True)
                else:
                    delivery = _notice_delivery(entry.keeper, entry.item, feedback.request, status)
                    if isinstance(delivery, ListFeedbackDelivery):
                        _ = send_notice(delivery)
        except Exception as error:
            print(f"List feedback recovery {entry.key}: {error}", file=sys.stderr)


def count_link(page: str, place: str, text: str) -> str:
    """Open the count's page through the console navigation."""
    path = console_paths.console_place_url(page, place)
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


def staff_label(members: staff.StaffSnapshot, identity: list_records.ItemOwner) -> str:
    return re.sub(r"(?:-unit)+\Z", "", owner_name(members, identity)) or str(identity)


def staff_order(members: staff.StaffSnapshot, identity: list_records.ItemOwner) -> tuple[str, str]:
    """Order the producer tabs and the org chart columns by the shown name (List 1103)."""
    return staff_label(members, identity).casefold(), str(identity)


def staff_chips(members: staff.StaffSnapshot, identities: Iterable[list_records.ItemOwner],
                counts: Counter[str]) -> list[record_table.Chip]:
    """Build a counted chip for each staff ID, in name order."""
    ordered = sorted(identities, key=lambda identity: staff_order(members, identity))
    return [record_table.Chip("all", "All", counts["all"]),
            *(record_table.Chip(f"staff:{identity}", html.escape(staff_label(members, identity)), counts[f"staff:{identity}"])
              for identity in ordered)]


def read_tag_query(value: str) -> tuple[str, ...]:
    def reject_constant(token: str) -> None:
        raise ValueError(f"Invalid JSON value: {token}")

    if not value:
        return ()
    try:
        tags = cast(object, json.loads(value, parse_int=float, parse_constant=reject_constant))
    except (ValueError, RecursionError):
        return ()
    if not isinstance(tags, list):
        return ()
    # An old link can name '#gpuhana'; a tag name has no '#' now (List 2517).
    return tuple(dict.fromkeys(tag.lstrip("#") for tag in cast(list[object], tags)
                               if isinstance(tag, str) and tag.lstrip("#") and not list_records.tag_character_error(tag)))


def studio_cache_query(query: str) -> str:
    """Keep only query values that affect the Studio document."""
    if not query:
        return ""
    fields = parse_qs(query, keep_blank_values=True)
    # The render also uses the presence of a query to show its empty message.
    selected: list[tuple[str, str]] = []
    for name in sorted(set(fields).intersection(LIST_QUERY_FIELDS)):
        values = fields[name]
        if name == "key":
            selected.extend((name, key) for key in sorted(set(values)))
        elif name == "q":
            selected.extend((name, term) for term in values)
        else:
            selected.append((name, values[0]))
    return urlencode(selected) or "_="


@dataclass(frozen=True)
class ListQuery:
    selected: dict[str, str]
    tags: tuple[str, ...]
    words: str
    keys: frozenset[str]
    item: str
    reveal: bool

    @classmethod
    def read(cls, query: str, items: list[ListRecord], producers: set[list_records.ItemOwner],
             aliases: Mapping[str, str], *, untyped: bool, model: list_settings.Model) -> ListQuery:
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
            "type": kind if kind in (type_value(t) for t in list_workflows.offered_types(model)) or (untyped and kind == NO_TYPE) else "",
            "show": show if show in ListChip and show != ListChip.ALL else "",
            "owner": owner if owner and any(entry.item.owner == owner for entry in items) else "",
            "producer": producer if producer in producers else "",
        }, read_tag_query(first("tag")), first("q"), keys,
                   item, first("reveal") == "1")

    def eligible(self, entry: ListRecord, text: SearchText, search: str, labels: SearchLabels, *, members: staff.StaffSnapshot, parked: bool,
                 pill: ListChip | None = None, new_answer: bool = False) -> bool:
        item = entry.item
        if self.keys and entry.key not in self.keys:
            return False
        if search:
            if item.record_details and matches_investigation(investigation_search(item, members), search):
                return True
            marks = row_marks(item, pill, new_answer=new_answer)
            search_values = {"number": str(item.number), "ownerName": text.owner, "title": text.title,
                             "state": labels.states[shown_state(item, pill)],
                             "marks": " ".join(labels.marks[mark] for mark in marks),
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


def top_item_band(entry: ListRecord, today: datetime, names: staff_names.StaffNames,
                  *, links: Callable[[], ListLinks], definition: workflow.Definition) -> str:
    item = entry.item
    eta = item_eta_text(item, today)
    progress = item_progress(item, names, schedule_display(item))
    return top_band(f"staff:{item.producer}", '<div class="list-top-what">'
                    + titled_item_link(entry)
                    + '<div class="list-top-next">' + progress.next_step_cell(
                        item, lambda: AnswerLinks(entry.keeper, links(), item.number), location=item_links.ItemLinkLocation.STUDIO_ROW)
                    + '</div></div>'
                    + '<div class="list-top-meta">'
                    + item_state_badges(item, question_late=the_list.question_late(item, entry.keeper), definition=definition)
                    + '<small>ETA ' + html.escape(eta) + '</small></div>')


def top_band_rules(producers: Iterable[list_records.ItemOwner]) -> str:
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
              producers: Iterable[list_records.ItemOwner], *, links: Callable[[staff.StaffId], ListLinks],
              definition: workflow.Definition) -> str:
    """Show the band of the selected Producer tab."""
    bands = (top_item_band(entry, today, names, links=partial(links, entry.keeper), definition=definition) for entry in sorted(top_items, key=lambda entry: entry.item.producer))
    return ('<div class="list-top-bands"><style>' + top_band_rules(producers) + '</style>'
            + ''.join(bands) + top_band("none", NO_TOP_ITEM) + '</div>')


type OwnerDisplay = Callable[[ListRecord | the_list.ListProjection], tuple[str, str, str]]


def owner_displays(names: staff_names.StaffNames, facts: Mapping[str, the_list.StudioRowFacts]) -> OwnerDisplay:
    """Use the saved review owner only when an imported change has no staff name."""
    @cache
    def display(identity: list_records.ItemOwner, owner: str) -> tuple[str, str, str]:
        cell = ('<span class="list-owner-name">' + '<wbr>'.join(
            f'<span>{names.html(identity, part[0])}</span>' for part in re.finditer(r"[^-]*-|[^-]+", owner)) + '</span>')
        return cell, owner.casefold(), normalize_search_text(owner)

    lookup = cache(partial(owner_name, names.members))

    def owner_display(entry: ListRecord | the_list.ListProjection) -> tuple[str, str, str]:
        item = entry.item if isinstance(entry, ListRecord) else entry.summary
        owner = lookup(item.owner)
        if owner == staff.NAME_UNAVAILABLE and item.reviews and item.state is list_records.ItemState.CLOSED:
            data = facts[entry.key] if isinstance(entry, ListRecord) else entry.studio.facts
            keeper = entry.keeper if isinstance(entry, ListRecord) else entry.summary.keeper
            if the_list.projected_import(keeper, item.id, data):
                owner = imported_owner_name(names.members, item.reviews)
        return display(item.owner, owner)

    return owner_display


def list_changes(root: Path, entries: Iterable[ListRecord], members: staff.StaffSnapshot, zone: ZoneInfo) -> ReviewRecords:
    keys = {key for entry in entries for key in entry.item.reviews}
    return review_page.read_linked_changes(root, keys, members, zone=zone)


def read_search_words() -> dict[str, tuple[str, str]]:
    """Read request text and Closed sort text only for a search or sort."""
    def read_legacy(keeper: staff.StaffId, item: list_records.ListItem, row: the_list.ListProjection | None
                    ) -> tuple[str, tuple[str, str]]:
        words = search_words_for_item(item)
        if row is not None:
            row.studio.facts["search_words"] = words
        return f"{keeper}/{item.id}", words

    rows = the_list.display_projected_list_records(
        lambda row: (row.summary.key, words) if (words := row.studio.facts.get("search_words")) is not None else None,
        read_legacy)
    return dict(rows)


def row_search_words(entries: Iterable[ListRecord]) -> dict[str, tuple[str, str]]:
    return {entry.key: search_words_for_item(entry.item) for entry in entries}


def search_words_for_item(item: list_records.ListItem) -> tuple[str, str]:
    return (normalize_search_text(request_search_words(item)),
            item.next_step.casefold() if item.state is list_records.ItemState.CLOSED else "")


def closed_search_text(entry: ListRecord, owner_display: OwnerDisplay,
                       search_words: Mapping[str, tuple[str, str]]) -> SearchText:
    return SearchText(owner_display(entry)[2], normalize_search_text(entry.item.title),
                      search_words.get(entry.key, ("", ""))[0])


def closed_filter_rows(closed: list[ListRecord], owner_display: OwnerDisplay, members: staff.StaffSnapshot,
                       search_words: Mapping[str, tuple[str, str]]) -> str:
    """Give the filter values of the Closed rows before the rows load."""
    rows: list[dict[str, str]] = []
    for entry in closed:
        item, text = entry.item, closed_search_text(entry, owner_display, search_words)
        row = {"key": entry.key, "number": str(item.number), "owner": record_table.identity_value(str(item.owner)),
               "producer": record_table.identity_value(item.producer), "itemType": type_value(list_records.item_type(item)),
               "state": item.state.value, "parked": "false", "title": text.title, "ownerName": text.owner}
        if sources := investigation_search(item, members):
            row["investigations"] = sources
        if item.title != text.title:
            row["displayTitle"] = item.title
        if text.request:
            row["requestWords"] = text.request
        if item.tags:
            row["tags"] = json.dumps([tag.text for tag in item.tags], ensure_ascii=False)
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def closed_version(filter_rows: str, today: datetime, *, pictures: PictureLinkStore, closed: list[ListRecord],
                   facts: Mapping[str, the_list.StudioRowFacts]) -> str:
    """Change when a Closed row, its picture, or the day changes."""
    revisions = tuple((entry.key, facts[entry.key]["revision"],
                       picture_versions(pictures, entry.keeper, entry.item.id, facts[entry.key]["picture_urls"])) for entry in closed)
    return hashlib.sha256(f"{today.date()}\n{filter_rows}\n{revisions!r}".encode()).hexdigest()[:24]


def project_studio_row(keeper: staff.StaffId, item: list_records.ListItem, revision: str
                       ) -> tuple[the_list.StudioRowFacts, the_list.ClosedRowDisplay | None]:
    """Derive the Studio row from the full List record during publication."""
    entry = ListRecord(keeper, item)
    log = facts_log(entry)
    numbers, tags = prose_references(entry, log)
    names = staff_names.StaffNames(staff.StaffSnapshot(()), read_colors=False)
    pictures: dict[str, None] = {}
    if any(has_picture_link_text(source.text) for source in item_link_sources(item, item.log, item.next_step)):
        for source in sorted(item_link_sources(item, log.url_candidates, item.next_step), key=lambda source: source.time):
            for link in item_url_matches(source.text):
                if has_picture_link_text(link.text):
                    pictures[link.text] = None
    notices = tuple(the_list.feedback_requests(item).values())
    missing = notice_failures(notices)
    feedback = ("", "", "")
    if isinstance(sent := the_list.feedback_notice_time(item), datetime):
        latest = next((notice for notice in reversed(notices) if notice.can_deliver() and not notice.assignment_notice), None)
        if latest is not None and latest.state == "alerted" and not latest.retry_after_alert:
            feedback = (sent.isoformat(), latest.recipient_id(keeper), latest.alerted_to)
    if not feedback[0]:
        for notice in reversed(notices):
            if notice.failed_recipients and notice.state == "alerted" and notice.alerted_to:
                # The failure line already names the missing recipients.
                feedback = ("", "", notice.alerted_to)
                break
    question_kind = the_list.question_item(item)
    question_updates = (the_list.question_row_updates(item)
                        if isinstance(question_kind, list_records.QuestionItemKind) else ())
    question_read_updates = [seen.fingerprint if isinstance(seen, list_records.UnreadUpdate) else seen.value
                             for seen in the_list.question_read_updates(item)]
    times = list_records.unread_reply_times(item)
    words = {entry.what.identity: hashlib.sha256(entry.what.words.encode()).hexdigest() for entry in item.log
             if isinstance(entry.what, list_records.ReturnedAnswer) and entry.what.identity in times}
    replies = [(identity.source_key, identity.exchange_id, moment.isoformat(), words.get(identity, ""))
               if isinstance(identity, list_records.ReturnedAnswerId) else ("", identity, moment.isoformat(), "")
               for identity, moment in times.items()]
    progress = item_progress(item, names, schedule_display(item))
    facts: the_list.StudioRowFacts = {
        "revision": revision,
        "closed_import": the_list.closed_import(item),
        "unread_at": item.unread_at.isoformat() if isinstance(item.unread_at, datetime) else "",
        "unread_delivery": the_list.unread_delivery(item),
        "asked_after_park": the_list.asked_after_park(item),
        "followup": the_list.has_open_followup(item),
        "answer_seen": the_list.question_can_mark_read(item, frozenset(times)),
        "state_entered": entered.isoformat() if isinstance(entered := shown_state_time(item, times.values()), datetime) else "",
        "follow_scheduled": the_list.follow_scheduled(item) is not None,
        "repair_step": bool(progress.repair_producer_html),
        "feedback": feedback,
        "answer_deliveries": tuple(ask.go_id for ask in item.asks if ask.go_id),
        "choice_names": missing,
        "choice_failures": tuple(missing),
        "review_version": html.unescape(review_version(item)),
        "question_review_key": the_list.original_question_link(item),
        "prose_numbers": numbers,
        "prose_tags": tags,
        "picture_urls": tuple(pictures),
        "question_updates": question_updates,
        "question_read_updates": question_read_updates,
        "replies": replies,
        "search_words": search_words_for_item(item),
        "feedback_recovery": any(_feedback_needs_preparation(notice) or feedback_waits(notice)
                                 for notice in notices) or bool(the_list.open_questions_back(item))
                             or bool(item.conversation and the_list.waiting_work_questions(item.conversation, item.closed)),
    }
    if item.state is not list_records.ItemState.CLOSED:
        return facts, None
    return facts, {
        "revision": revision,
        "opened": item.opened.isoformat() if isinstance(item.opened, datetime) else "",
        "unread_at": facts["unread_at"],
        "report": report.kind.value if isinstance(report := list_records.ask_report(item), list_records.ListReport) else "",
        "report_since": facts["state_entered"],
        "question_kind": question_kind.value if isinstance(question_kind, list_records.QuestionItemKind) else "",
        "question_update": the_list.question_row_revision(question_updates, NO_CHANGE_KEYS),
        "question_read_updates": question_read_updates,
        "review_keys": linked_review_keys(item),
        "feedback": feedback,
        "choice_failures": facts["choice_failures"], "choice_names": facts["choice_names"],
        "prose_numbers": numbers,
        "prose_tags": tags,
        "picture_urls": tuple(pictures),
    }


def projected_replies(facts: the_list.StudioRowFacts, changes: ItemChangesSection) -> UnreadItemReplies:
    linked = tuple(LinkedChangeReply(change, answer) for change, _ in changes.linked
                   for answer in review_page.unread_linked_change_answers(change))
    visible = {(reply.change.key, reply.answer.time,
                hashlib.sha256(reply.answer.words.removeprefix("Answer: ").encode()).hexdigest()) for reply in linked}
    times: dict[list_records.UnreadAnswerId, datetime] = {}
    for key, identity, saved_time, digest in facts["replies"]:
        moment = datetime.fromisoformat(saved_time)
        if (key, moment, digest) not in visible:
            times[list_records.ReturnedAnswerId(key, identity) if key else identity] = moment
    return UnreadItemReplies(times, linked)


def picture_versions(pictures: PictureLinkStore, keeper: staff.StaffId, item_id: str, urls: Iterable[str]) -> (
        tuple[tuple[str, tuple[tuple[str, str], ...], str], ...]):
    versions: dict[str, tuple[str, tuple[tuple[str, str], ...], str]] = {}
    for url in urls:
        if isinstance(identity := pictures.links.picture_id(url, urlsplit(url)), str):
            try:
                record = images.list_link_picture(pictures.root, identity)
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                continue
            if not isinstance(record, image_store.PictureUnavailable):
                versions[record["id"]] = (record["id"], images.shown_files(record), record["title"])
    for record in pictures.linked_to(keeper, item_id):
        versions[record["id"]] = (record["id"], images.shown_files(record), record["title"])
    return tuple(versions.values())


def closed_row(row: the_list.ListProjection, display: the_list.ClosedRowDisplay, index: int, *, model: list_settings.Model,
               verdicts: Mapping[str, str],
               names: staff_names.StaffNames, today: datetime, secret: str,
               owner_display: OwnerDisplay, links: ListLinks,
               pictures: PictureLinkStore, definition: workflow.Definition, change_keys: frozenset[str]) -> str:
    item = row.summary
    owner_cell, owner_sort, owner_search = owner_display(row)
    producer = owner_name(names.members, item.producer)
    unread = display["unread_at"]
    pill = ListChip.CLOSED if display["question_kind"] or item.kind is list_records.ItemType.QUESTION else None
    values: tuple[object, ...] = (item.number, owner_sort, producer.casefold(), (2, ""), item.title.casefold(),
              item.state.value.casefold(), "", datetime.fromisoformat(unread).timestamp() if unread else 0)
    if model is list_settings.Model.NEW:
        values += (None,)
    attributes = {
        "key": item.key, "number": str(item.number), "owner": str(item.owner), "producer": item.producer,
        "item-type": type_value(item.kind), "state": item.state.value, "marks": "[]", "unread": str(bool(unread)).lower(),
        "parked": "delivered" if item.parked_until is list_records.ParkUntilDelivered.DELIVERED else "false",
        "waiting-for-answer": "false", "open-question": "false", "reply-chip": ListChip.CLOSED.value,
        "reply-pill": pill or "", "unpark-reply-chip": ListChip.CLOSED.value, "unpark-reply-pill": pill or "",
        "unread-delivery": "false",
        "unread-answer": "false", "title": normalize_search_text(item.title), "owner-name": owner_search,
        "order": str(CLOSED_ROW_ORDER + index), "sort-values": json.dumps(values, ensure_ascii=False),
    }
    if sources := investigation_search(row.studio.display, names.members):
        attributes["investigations"] = sources
    if item.producer == item.keeper:
        attributes["keeper-produces"] = "true"
    if display["report"]:
        attributes["report"] = display["report"]
    if display["question_kind"]:
        attributes.update({"question-item": display["question_kind"], "question-update": display["question_update"],
                           "question-read-updates": json.dumps(display["question_read_updates"])})
    if display["review_keys"]:
        attributes["list-review-keys"] = json.dumps(display["review_keys"], ensure_ascii=False)
    imported = the_list.projected_import(item.keeper, item.id, row.studio.facts)
    shows_reviews = not imported and any(key not in change_keys for key in display["review_keys"])
    if shows_reviews:
        attributes["closed-review-version"] = row.studio.facts["review_version"]
    if row.tags:
        attributes["tags"] = json.dumps(row.tags, ensure_ascii=False)
    row_id = item.key.replace("/", "-")
    panel = f"list-detail-{row_id}"
    created = item_created_text(list_records.time_value(display["opened"]), today.tzinfo)
    number = page_frame.list_row_toggle(str(item.number), f"Show item {item.number}",
                                        aria_controls=panel, id=f"list-toggle-{row_id}",
                                        **({"aria_description": created} if created else {}))
    title = type_icon(item.kind, model=model, definition=definition) + '<strong>' + html.escape(item.title) + '</strong>'
    state = item_state_badges(item, pill, show_saved_answer=False, definition=definition)
    if isinstance(row.studio.display.report, list_records.ListReport) and display["report_since"]:
        state += '<small data-list-state-time>Since ' + time_html(datetime.fromisoformat(display["report_since"]), today) + '</small>'
    if imported:
        if item.reviews:
            state += verdicts.get(item.reviews[0], "")
    elif shows_reviews:
        state += CHECKING_REVIEWS
    state += choice_failure_line(display.get("choice_failures", ()), names, display.get("choice_names", {}))
    state += feedback_notice_html(display["feedback"], names, today)
    eta = (f'<span class="list-eta" id="list-eta-{html.escape(row_id)}" tabindex="0" title="—">'
           '<span class="list-eta-text">—</span><span class="list-eta-full" aria-hidden="true">—</span></span>')
    cells = (number, owner_cell, field_html("producer", item.producer, today, names, definition=definition), eta,
             title + row_tags(row.tags), state, "—")
    targets = item_links.named_targets(AnswerLinks(item.keeper, links, item.number),
                                       display["prose_numbers"], display["prose_tags"])
    prose_version = prose_links_version(targets, (), row.studio.facts)
    sequence = links.sequence_version(item, today, model=model)
    version_data = (display["revision"], sequence, picture_versions(pictures, item.keeper, item.id, display["picture_urls"]), prose_version)
    version_data += item_details.screenshot_version(row.studio.display)
    version = hmac.new(secret.encode(), repr(version_data).encode(), hashlib.sha256).hexdigest()[:24]
    if model is list_settings.Model.NEW:
        cells = (*cells[:2], "", *cells[2:])
    return list_row_markup(attributes, panel, cells, version, prose_version, hidden=True,
                           labels=RANK_HEADERS if model is list_settings.Model.NEW else HEADERS)


def linked_closed_row(entry: ListRecord, index: int, *, model: list_settings.Model,
                      names: staff_names.StaffNames, today: datetime, secret: str,
                      owner_display: OwnerDisplay, links: ListLinks,
                      pictures: PictureLinkStore, facts: the_list.StudioRowFacts, definition: workflow.Definition,
                      reviews: ReviewDisplay = LinkedReviewRead.AFTER_RENDER,
                      change_keys: frozenset[str] = NO_CHANGE_KEYS) -> str:
    owner_cell, owner_sort, owner_search = owner_display(entry)
    reply = ListReply(ListChip.CLOSED, reply_pill(entry.item, ListChip.CLOSED))
    return item_rows(
        entry, names, today, CLOSED_ROW_ORDER + index, secret, reviews, model=model, pictures=pictures, owner_cell=owner_cell, owner_sort=owner_sort,
        search_text=SearchText(owner_search, normalize_search_text(entry.item.title), ""), parked=False,
        open_question=False, open_followup=False, open_ask=False, needs_me=False,
        visibility=list_question_delivery.QuestionAttention(), replies=UnreadItemReplies(), schedule=list_records.NoSchedule.UNSET,
        mark=TopPriorityMark.HIDDEN, hidden=True, step=list_records.NoStep.ABSENT,
        links=links, reply=reply, unparked_reply=reply, facts=facts, definition=definition,
        change_keys=change_keys)


def list_routing(members: staff.StaffSnapshot, settings: conf.ConfigRead) -> the_list.ListQuestionRouting:
    seconds = settings.number("page_refresh_seconds")
    availability_seconds = settings.value("list.producer_availability_seconds", float, default=seconds)
    return the_list.ListQuestionRouting(
        members, check_available=partial(_list_producer_availability.check, max_age=availability_seconds))


@dataclass(frozen=True)
class ClosedChangeSelection(review_items.ReviewRecordPaths):
    """Read complete tables for verdicts. Route only the linked changes."""

    linked: set[str]

    @override
    def includes(self, path: Path, key: str = "") -> bool:
        return path in self.paths and (not key or key in self.linked)


def closed_reviews(root: Path, closed: Sequence[the_list.ListProjection], members: staff.StaffSnapshot,
                   zone: ZoneInfo) -> tuple[ReviewRecords, dict[str, str]]:
    keys = {key for row in closed for key in row.summary.reviews}
    imports = {row.summary.reviews[0] for row in closed if row.summary.reviews
               and the_list.projected_import(row.summary.keeper, row.summary.id, row.studio.facts)}
    verdicts = {key: import_verdict([key]) for key in imports if key.startswith("proposal/")}
    tables = review_page.linked_change_paths(frozenset(keys))
    for key in imports:
        if HANA_HISTORY.fullmatch(key):
            path = change_review.lists_directory() / f"{change_review.PREFIX}hana.md"
            tables.setdefault(path, set()).add(key)
    if not tables:
        return {}, verdicts
    # The reader retains complete tables even when a change has no current owner.
    sources = review_items.LinkedReviewSourceStamps()
    selection = ClosedChangeSelection({path: change_review.ALL_REVIEW_ROWS if imports.intersection(wanted)
                                       else frozenset(wanted) for path, wanted in tables.items()}, keys)
    changes = {item.key: review_items.normalize_times(item, zone) for item in
               review_items.change_items(root, members, zone=zone, sources=sources, selection=selection)}
    for (path, _), snapshot in sources.change_lists.items():
        if path.is_symlink():
            continue
        owner = path.stem.removeprefix(change_review.PREFIX)
        for fields in snapshot.reviewed:
            key = owner + "/" + fields["#"]
            if key in imports and (verdict := fields.get("Verdict")):
                verdicts[key] = f"<small>{html.escape(verdict)}</small>"
    for path in tables.keys() - {path for path, _ in sources.change_lists}:
        verdicts.update((key, f"<small>{REVIEW_UNAVAILABLE}</small>") for key in imports.intersection(tables[path]))
    return changes, verdicts


@change_store.session
def render_closed_rows(root: Path, *, held_unlinks: HeldSequenceUnlinks | None = None) -> bytes:
    """Render the Closed rows that the page reads after its first paint."""
    definition = workflow.read()
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    scan = the_list.list_projections()
    closed = sorted((row for row in scan.rows if not row.summary.has_unread_reply
                     and row.closed is not the_list.NoClosedRow.OPEN
                     and not the_list.has_open_question(row.studio.display)), key=lambda row: the_list.order(row.summary))
    zone = user_zone()
    today = datetime.now(zone)
    secret = form_secret(root)
    owner_display = owner_displays(names, {})
    folder_identity = cache(list_records.list_folder_identity)
    folder_links = projected_folder_links(scan, held_unlinks, folder_identity, {})
    pictures = PictureLinkStore(root)
    changes, verdicts = closed_reviews(root, closed, members, zone)
    linked = ((row, _linked_changes(row.summary.keeper, row.summary, changes)) for row in closed)
    selected = ((row, row.closed, section.keys) for row, section in linked if row.closed is not the_list.NoClosedRow.OPEN
                and not any(True for change, _ in section.linked for _ in review_page.unread_linked_change_answers(change)))
    model = studio_model(members)
    body = ''.join(closed_row(row, display, index, model=model, verdicts=verdicts, names=names, today=today, secret=secret,
                              pictures=pictures, owner_display=owner_display, links=folder_links[folder_identity(row.summary.keeper)],
                              definition=definition, change_keys=change_keys)
                   for index, (row, display, change_keys) in enumerate(selected)).encode()
    if scan.unindexed:
        body += b"<template data-closed-rows-pending></template>"
    return page_frame.complete_detail(body)


def projected_folder_links(scan: the_list.ListProjectionScan,
                           held_unlinks: HeldSequenceUnlinks | None,
                           folder_identity: Callable[[staff.StaffId], Path],
                           closed_imports: Mapping[Path, Collection[int]]) -> dict[Path, ListLinks]:
    by_folder: dict[Path, list[the_list.ListProjection]] = {}
    versions = dict(scan.link_versions)
    published: dict[Path, tuple[the_list.ListLinkVersion, the_list.ListProjectionLinks]] = {}
    for row in scan.rows:
        by_folder.setdefault(folder_identity(row.summary.keeper), []).append(row)
    links: dict[Path, ListLinks] = {}
    for folder, grouped in by_folder.items():
        index = the_list.projection_links(tuple(grouped))
        if folder in versions:
            published[folder] = versions[folder], index
        held = () if held_unlinks is None else held_unlinks.get(record_store.live_list_folder(folder), ())
        links[folder] = ListLinks.projected(grouped[0].summary.keeper, index, held, closed_imports.get(folder, ()))
    with _link_lock:
        _published_links.clear()
        _published_links.update(published)
    return links


TOP_ITEM_BAND_TEMPLATE = top_band("none", '<div class="list-top-what">'
    + '<a data-record-jump></a><div class="list-top-next"></div></div>'
    + '<div class="list-top-meta"><small></small></div>')
# The Item column takes the remaining width.
LIST_COLUMNS = ('<colgroup><col class="list-number-column"><col class="list-owner-column">{}<col class="list-producer-column">'
                '<col class="list-eta-column"><col><col class="list-state-column"><col class="list-next-step-column">'
                '</colgroup>')


class StudioRows(Enum):
    RECORDS = "read the records for a standalone document"
    PUBLISHED = "serve the published rows"


@record_store.shared_record_folders()
@change_store.session
def render(root: Path, *, include_counts: bool = True, defer_counts: bool = False, defer_links: bool = False,
           status: change_page.DeliveryStatus | Literal["standalone"] = "standalone",
           review_records: ReviewRecords | LinkedReviewRead = LinkedReviewRead.FROM_DISK, query: str = "",
           held_unlinks: HeldSequenceUnlinks | None = None, rows_from: StudioRows = StudioRows.RECORDS,
           source_stamps: dict[Path, record_store.FileStamp] | None = None,
           request_token: str = "") -> bytes:
    """Render the Studio page."""
    definition = workflow.read()
    started, read_at = time.perf_counter(), time.time()
    zone = user_zone()
    today = datetime.fromtimestamp(read_at, zone)
    pictures = PictureLinkStore(root)
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    folder_aliases: dict[Path, list[staff.StaffId]] = {}
    failures = record_store.RecordReadFailures()
    folder_identity = cache(list_records.list_folder_identity)
    show_closed = settings_page.studio_shows_closed(root)
    imports: the_list.DeferredImports = {}
    model = studio_model(members)
    work = model is list_settings.Model.NEW
    steps: dict[str, list_records.WorkStep | list_records.NoStep] = {}
    plans: dict[str, plan_panel.PlanView] = {}
    summaries: list[list_records.ListSummary] = []
    closed_imports: dict[Path, set[int]] = {}
    if rows_from is StudioRows.PUBLISHED:
        fields = parse_qs(query)
        scan = the_list.list_projections(sources=failures, aliases=folder_aliases, source_stamps=source_stamps,
                                         defer_imports=None if show_closed else imports)
        snapshot = [ListRecord(row.summary.keeper, row.studio.display)
                    for row in sorted(scan.rows, key=lambda row: the_list.order(row.summary))]
        facts = {row.summary.key: row.studio.facts for row in scan.rows}
        if work:
            summaries = [row.summary for row in scan.rows]
            for keeper, identities in imports.items():
                closed_imports.setdefault(folder_identity(keeper), set()).update(int(identity[1:]) for identity in identities)
            steps = {row.summary.key: row.summary.step for row in scan.rows}
            plans = plan_panel.page_views(((row.summary.key, row.summary.keeper, row.summary, row.studio.facts)
                                           for row in scan.rows), folder_identity, today)
        requested = set(fields.get("item", []) + fields.get("key", []))
        for keeper, identities in imports.items():
            aliases_for_folder = folder_aliases.get(folder_identity(keeper), [keeper])
            for address in requested:
                owner, _, identity = address.partition("/")
                if owner not in aliases_for_folder or identity not in identities or f"{keeper}/{identity}" in facts:
                    continue
                item = list_records.load(keeper, identity)
                entry = ListRecord(keeper, item)
                snapshot.append(entry)
                if work:
                    steps[entry.key] = list_records.shown_step(item)
                facts[entry.key] = project_studio_row(keeper, item, hashlib.sha256(repr(item).encode()).hexdigest())[0]
        folder_links = projected_folder_links(scan, held_unlinks, folder_identity, closed_imports)
        request_text = read_search_words() if parse_qs(query).get("q") else {}
        search_url = f' data-row-search-url="{studio_page.PAGE_PATH}?{ROW_SEARCH_QUERY}"'
        unindexed = scan.unindexed
    else:
        snapshot = records(include_closed=True, sources=failures, aliases=folder_aliases)
        if work:
            summaries = [the_list.list_summary(entry.keeper, entry.item) for entry in snapshot]
        facts = {entry.key: project_studio_row(entry.keeper, entry.item,
                                              hashlib.sha256(repr(entry.item).encode()).hexdigest())[0]
                 for entry in snapshot}
        if work:
            steps = {entry.key: list_records.shown_step(entry.item) for entry in snapshot}
            plans = plan_panel.page_views(((entry.key, entry.keeper, entry.item, facts[entry.key])
                                           for entry in snapshot), folder_identity, today)
        folder_links = ListLinks.of_records(snapshot, held_unlinks)
        request_text = row_search_words(snapshot)
        search_url = ""
        unindexed = False
    if plans:
        snapshot = [ListRecord(entry.keeper, plans[entry.key].shown(entry.item)) if entry.key in plans else entry
                    for entry in snapshot]
    shared_folders = {keeper: keepers for keepers in folder_aliases.values() if len(keepers) > 1
                      for keeper in keepers}
    aliases = {f"{alias}/{entry.item.id}": entry.key for entry in snapshot
               for alias in shared_folders.get(entry.keeper, ()) if alias != entry.keeper}
    changes = list_changes(root, snapshot, members, zone)
    closed = [entry for entry in snapshot if entry.item.state is list_records.ItemState.CLOSED
              and not the_list.has_open_question(entry.item)
              and not projected_replies(facts[entry.key], item_changes(entry, changes))]
    hidden_closed_keys = {entry.key for entry in closed}
    items = [entry for entry in snapshot if entry.key not in hidden_closed_keys]
    targets = {(folder_identity(entry.keeper), number)
               for entry in snapshot for number in linked_numbers(entry.item)}
    if status == "standalone":
        status = change_page.DeliveryStatus(root)
    reviews_by_row: dict[str, ReviewRecords] = {}
    defer_links = defer_links or defer_counts
    defer_reviews = review_records is LinkedReviewRead.AFTER_RENDER
    review_links_unavailable = False
    review_sources = review_items.LinkedReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
    review_rows = [entry for entry in items if review_detail_keys(entry.item, original_question=facts[entry.key]["question_review_key"])]
    if review_rows and review_records is not LinkedReviewRead.AFTER_RENDER:
        try:
            selected = linked_review_rows(root, members, review_records, (entry.item for entry in review_rows),
                                          defer_missing=include_counts and defer_links, sources=review_sources,
                                          original_questions=(facts[entry.key]["question_review_key"] for entry in review_rows))
            reviews_by_row = dict(zip((entry.key for entry in review_rows), selected, strict=True))
        except (OSError, ValueError, change_review.ChangeReviewError):
            review_links_unavailable = True
            defer_reviews = True
    ordered_items = [(entry, the_list.parking_active(entry.item.parked_until, today),
                      schedule_display(entry.item)) for entry in items]
    def row_order(row: tuple[ListRecord, bool, DisplayedSchedule]) -> tuple[int, float]:
        entry, parked, schedule = row
        if isinstance(schedule, list_records.NoSchedule):
            return int(parked), 0
        eta, _ = displayed_work(entry.item, schedule)
        return (2, eta.timestamp()) if isinstance(eta, datetime) else (3, 0)

    ordered_items.sort(key=row_order)
    park_deadline = min((deadline.timestamp() for entry, parked, _ in ordered_items
                         if parked and isinstance(deadline := entry.item.parked_until, datetime)), default=None)
    deadline_attr = f' data-park-deadline="{park_deadline}"' if park_deadline is not None else ''
    secret = form_secret(root)
    producers = studio_page.producer_ids(members, (entry.item.producer for entry in (*items, *closed)))
    untyped = any(isinstance(list_records.item_type(entry.item), list_records.NoItemType) for entry in (*items, *closed))
    queued = (owner_work.queued_work(summaries, today, zone, closed_imports=chain.from_iterable(closed_imports.values()))
              if work else {})
    selection = ListQuery.read(query, items, producers, aliases, untyped=untyped, model=model)
    selected_tags = frozenset(selection.tags)
    chip_totals: dict[str, Counter[str]] = {facet.name: Counter() for facet in FILTER_FACETS}
    search = normalize_search_text(selection.words.strip(QUERY_WHITESPACE))
    labels = search_labels(definition)
    owners: set[list_records.ItemOwner] = set()
    rows: list[str] = []
    linked_row = ''
    deferred_links = False
    shown = 0
    top_items: list[ListRecord] = []
    settings = conf.read("review_links")
    seconds = settings.number("page_refresh_seconds")

    owner_display = owner_displays(names, facts)

    for index, (entry, parked, schedule) in enumerate(ordered_items):
        row_facts = facts[entry.key]
        owners.add(entry.item.owner)
        mark = top_priority_mark(TopPriority.SHOWN, members, entry.item)
        if mark is TopPriorityMark.TOP_ITEM:
            top_items.append(entry)
        open_question = the_list.has_open_question(entry.item)
        visibility = (list_question_delivery.question_visibility(entry.keeper, entry.item, status, answer_seen=row_facts["answer_seen"]) if open_question
                      else list_question_delivery.QuestionAttention())
        linked_changes = item_changes(entry, changes)
        replies = projected_replies(row_facts, linked_changes)
        change_keys = linked_changes.keys
        asked_after_park = parked and row_facts["asked_after_park"]
        needs_me = the_list.needs_nate(entry.item, members, parked=parked, asked_after_park=asked_after_park)
        open_ask = bool(the_list.needs_me_asks(entry.item, members))
        agent_question = the_list.question_needs_nate(entry.item)
        open_followup = row_facts["followup"]
        answered_to_nate = the_list.answered_question_to_nate(entry.item)
        unread_reply = bool(replies)
        reply = item_reply(entry.item, parked=parked and not asked_after_park, unread_reply=unread_reply,
                           open_question=open_question, open_ask=open_ask, agent_question=agent_question,
                           open_followup=open_followup, answered_to_nate=answered_to_nate)
        unparked_reply = (item_reply(entry.item, parked=False, unread_reply=unread_reply, open_question=open_question,
                                     open_ask=open_ask, agent_question=agent_question, open_followup=open_followup,
                                     answered_to_nate=answered_to_nate)
                          if parked and not asked_after_park else reply)
        chip = (reply.chip if isinstance(reply.chip, ListChip) else
                list_chip(entry.item.state, parked=parked and not asked_after_park, marks=entry.item.marks))
        owner_cell, owner_sort, owner_search = owner_display(entry)
        search_text = SearchText(owner_search, normalize_search_text(entry.item.title),
                                 request_text.get(entry.key, ("", ""))[0])
        tags = {tag.text for tag in entry.item.tags}
        matches_tags = selected_tags <= tags
        late_reason = "" if entry.key in plans else the_list.late_reason(entry.item, today, zone=zone, model=model, followup=open_followup)
        matches_other_filters = (
            (show_closed or chip is not ListChip.CLOSED)
            and selection.eligible(entry, search_text, search, labels, members=members, parked=parked, pill=reply.state_pill,
                                   new_answer=shows_new_answer(entry.item, reply, replies))
            and count_list_row(entry, chip, selection.selected, chip_totals, needs_me=needs_me, open_ask=open_ask,
                               agent_question=agent_question, open_followup=open_followup,
                               parked=parked and not asked_after_park,
                               matches_tags=matches_tags, late=bool(late_reason)))
        visible = matches_other_filters and matches_tags
        linked = not visible and selection.reveals(entry, open_question)
        shown += visible
        reviews = reviews_by_row.get(entry.key, {})
        row_reviews: ReviewDisplay = LinkedReviewRead.AFTER_RENDER if defer_reviews else reviews
        detail_keys = review_detail_keys(entry.item, change_keys=change_keys, original_question=row_facts["question_review_key"])
        if detail_keys and (
            defer_reviews
            or (include_counts and defer_links and review_records is not LinkedReviewRead.FROM_DISK
                and any(key not in reviews for key in detail_keys))
        ):
            row_reviews = LinkedReviewRead.AFTER_RENDER
            deferred_links = True
        row = item_rows(entry, names, today, index, secret, row_reviews, model=model, pictures=pictures, owner_cell=owner_cell, owner_sort=owner_sort,
                        search_text=search_text, parked=parked, needs_me=needs_me, asked_after_park=asked_after_park,
                        open_question=open_question, open_followup=open_followup,
                        open_ask=open_ask, agent_question=agent_question, visibility=visibility, source_stamps=source_stamps,
                        replies=replies, schedule=schedule, mark=mark,
                        hidden=not (visible or linked), queued=queued.get(entry.key, owner_work.NoWork.NOT_IN_WORK),
                        links=folder_links.get(folder_identity(entry.keeper)) or ListLinks.empty(entry.keeper),
                        step=steps[entry.key] if work else list_records.NoStep.ABSENT,
                        plan=plans.get(entry.key, plan_panel.NoPanel.ABSENT),
                        document_version=plan_panel.document_version(
                            entry.keeper, entry.item, published=rows_from is StudioRows.PUBLISHED, sources=source_stamps
                        ) if entry.key in plans else (),
                        change_keys=change_keys, change_versions=linked_changes.linked,
                        inline_targets=inline_question_targets(entry, review_records),
                        reply=reply, unparked_reply=unparked_reply, facts=row_facts, late_reason=late_reason, definition=definition)
        if linked:
            linked_row = row
        else:
            rows.append(row)
    row_owners = owners.copy()
    # The Closed rows load after the first paint, but All, Closed and the other filters count them now.
    for index, entry in enumerate(closed):
        owners.add(entry.item.owner)
        tags = {tag.text for tag in entry.item.tags}
        matches_tags = selected_tags <= tags
        if show_closed and selection.eligible(entry, closed_search_text(entry, owner_display, request_text),
                                              search, labels, members=members, parked=False):
            _ = record_table.count_filter_row(
                FILTER_FACETS, {"itemType": type_value(list_records.item_type(entry.item)), "chip": ListChip.CLOSED,
                                "owner": entry.item.owner, "producer": entry.item.producer},
                selection.selected, chip_totals, staff_filters=STAFF_FILTERS, count_eligible=matches_tags)
        # A link can open its Closed item before the Closed rows load.
        if (folder_identity(entry.keeper), entry.item.number) in targets or selection.reveals(entry, False):
            row_owners.add(entry.item.owner)
            rows.append(linked_closed_row(entry, index, model=model, names=names, today=today, secret=secret, pictures=pictures,
                                   owner_display=owner_display,
                                   links=folder_links.get(folder_identity(entry.keeper)) or ListLinks.empty(entry.keeper),
                                   facts=facts[entry.key], definition=definition))
    owner_labels = json.dumps(sorted(owner_name(members, owner) for owner in row_owners))
    closed_rows = closed_filter_rows(closed, owner_display, members, request_text)
    search_version = hashlib.sha256("".join(row["revision"] for row in facts.values()).encode()).hexdigest()[:24]
    shows = show_chips(chip_totals["show"], item_type=selection.selected["type"], show=selection.selected["show"],
                       show_closed=show_closed, questions_to_me=model is list_settings.Model.NEW, definition=definition)
    types = type_chips(chip_totals["type"], untyped=untyped, model=model, definition=definition)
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
    eta_label = FIELD_LABELS["eta"]
    producer_color = names.label_color("producer")
    headings = RANK_HEADERS if work else HEADERS
    columns = LIST_COLUMNS.format('<col class="list-rank-column">' if work else '')
    headers = ''.join(
        f'<th scope="col" aria-sort="none"{" data-list-producer" if label == producer_label else ""}'
        + f'{" data-list-eta" if label == eta_label else ""}>'
        + f'<button type="button" id="list-sort-{index}" data-sort="{index}">{label}'
        + '<span data-sort-mark aria-hidden="true"></span></button></th>' for index, label in enumerate(headings)
    )
    colored_producer = names.role_label("producer", producer_label)
    linked_headers = ''.join(f'<th scope="col"{" data-list-eta" if label == eta_label else ""}>'
                             + f'{colored_producer if label == producer_label else label}</th>'
                             for label in headings)
    request_timeout = settings.whole("page_request_timeout_seconds")
    action_hover_hold = settings.whole("studio_action_hover_hold_ms")
    undo_seconds = settings_page.undo_seconds(root, settings)
    delivery_window = record_table.delivery_window_seconds(settings)
    park_retry = settings.number("frame_retry_seconds")
    card_motion = page_frame.CardMotion.read(settings)
    parking = html.escape(json.dumps(record_table.park_settings(settings)), quote=True)
    log_max_height = record_table.log_max_height_rem(settings)
    producer_property = f';--producer-label-color:{producer_color.css}' if isinstance(producer_color, account_colors.StaffRoleColor) else ''
    counts = counts_strip() if include_counts and not defer_counts else ''
    if defer_counts and (include_counts or deferred_links):
        counts_query = COUNTS_AND_LINKS_QUERY if deferred_links else COUNTS_QUERY
        counts = f'<div data-list-counts-url="{studio_page.PAGE_PATH}?{html.escape(counts_query)}"></div>'
    elif defer_links and deferred_links:
        counts += f'<div data-list-counts-url="{studio_page.PAGE_PATH}?{LINKS_QUERY}"></div>'
    unavailable = [f'List record {path.name}' for path in sorted(failures.unavailable)]
    if unindexed:
        unavailable.append("List rows awaiting an index update")
    if review_links_unavailable or review_sources.notices:
        unavailable.append('linked Review records')
    read_status = list_read_notice(unavailable)
    # The filter box and the count stay in the frozen top beside the picture tabs.
    frozen_controls = (studio_page.tabs(producer_chips, producer_selected) + '<div class="studio-side">'
                       + record_table.words_box('list-search', 'Filter by number, owner, item or state', value=words)
                       + '<div data-list-count role="status" aria-live="polite"></div></div>')
    script, version = (WORK_SCRIPT, WORK_VERSION) if work else (SCRIPT, SCRIPT_VERSION)
    if definition != workflow.FIXED:
        script = list_script(definition, work=work)
        version = list_script_version(script, work=work)
    content = (STYLE + studio_page.STYLE + (MOCKUP_STYLE + plan_panel.STYLE if work else "") + page_frame.item_type_symbols() + TITLE_EDITOR_TEMPLATE
               + '<p data-review-refresh-error role="status" hidden></p>'
               + f'<div data-list data-list-path="{studio_page.PAGE_PATH}" data-refresh-seconds="{seconds}"'
               + (f' data-delivery-seen-token="{html.escape(request_token, quote=True)}"' if request_token else '')
               + f' {SELECTED_PRODUCER}="{html.escape(producer_selected, quote=True)}"'
               + f' data-zone="{html.escape(zone.key, quote=True)}"'
               + f' data-request-timeout-seconds="{request_timeout}" data-delivery-window-seconds="{delivery_window}"'
               + f' data-action-hover-hold-ms="{action_hover_hold}"'
               + f' data-park-retry-seconds="{park_retry}"' + deadline_attr
               + f' data-undo-seconds="{undo_seconds}"'
               + f' data-undo-enabled="{str(undo_seconds > 0).lower()}"'
               + f' data-owner-labels="{html.escape(owner_labels, quote=True)}"'
               + f' data-tag-undo-seconds="{undo_seconds}"'
               + f' {card_motion.attributes()}'
               + f' data-item-aliases="{html.escape(json.dumps(aliases), quote=True)}"'
               + f' data-show-closed="{str(show_closed).lower()}"'
               + f' data-closed-rows="{html.escape(closed_rows, quote=True)}"'
               + f' data-closed-version="{closed_version(closed_rows, today, pictures=pictures, closed=closed, facts=facts)}"'
               + f' data-row-search-version="{search_version}"'
               + search_url
               + f' data-closed-rows-url="{studio_page.PAGE_PATH}?{CLOSED_ROWS_QUERY}"'
               + f' data-closed-reviews-url="{studio_page.PAGE_PATH}?{CLOSED_REVIEWS_QUERY}"'
               + f' data-parking="{parking}" style="--list-log-max-height:{log_max_height}rem{producer_property}">'
               + page_frame.title(studio_page.TITLE, "studio", version, frozen_controls=frozen_controls,
                                  status_companion=studio_page.view_switch(), warning=change_record_alert.studio_line())
               + '<div data-record-filters>'
               + filter_line(owner_chips, owner_selected, selection.tags)
               + record_table.chip_row('Type', types, selection.selected["type"] or "all")
               + '<div class="list-show-filter"><div class="list-show-controls">' + record_table.chip_row('Show', shows, show_selected)
               + _delivered_news_markup() + '</div>'
               + page_frame.action_failure("delivered-seen-failure")
               + '<p data-hidden-action-status role="status" hidden></p></div></div>'
               + top_bands(top_items, today, names, producers, definition=definition,
                           links=lambda keeper: folder_links.get(folder_identity(keeper)) or ListLinks.empty(keeper)) + read_status
               + '<p data-list-linked-read-failure role="status" hidden>Linked Review records are unavailable. '
               + '<button type="button" data-retry-linked-read>Retry</button></p>'
               + '<template data-top-item-band>' + TOP_ITEM_BAND_TEMPLATE + '</template>'
               + f'<template data-top-item-mark><span {TOP_ITEM_MARK_LABEL}>' + TOP_FLAG + '</span></template>'
               + '<p data-missing-item role="status" hidden></p>'
               + '<template data-producer-answering-template>' + producer_answering_note(names) + '</template>'
               + for_you_page.stops_section()
               + '<h2 class="stops-group" data-waits-heading hidden>Waits for you · <span data-waits-count>0</span> · oldest first</h2>'
               + '<div class="list-table">' + studio_page.LIST_TABLE_START + columns + '<thead><tr>' + headers + '</tr></thead>'
               + ''.join(rows) + '</table>'
               + f'<p data-empty{hide_empty}>No items in this view.</p></div>'
               + f'<section data-linked-item{hide_link}><h2 id="list-linked-heading">Linked item outside filters</h2>'
               + '<div class="list-table"><table aria-labelledby="list-linked-heading">' + columns
               + '<thead><tr>' + linked_headers + '</tr></thead>' + linked_row + '</table></div></section>'
               + counts + '</div>' + studio_page.LIST_END + studio_page.ORG_VIEW
               + DIALOGS + SCHEDULE_TEMPLATES + '<script>' + script + '</script>')
    page = page_frame.rendered(change_page.document(content, studio_page.TITLE), started, read_at)
    return page_frame.complete_detail(page)


DIALOGS = (VALUE_PICKER_TEMPLATE + OPEN_TAG_EDITOR_TEMPLATE
           + '<div id="list-tag-notices" aria-live="polite"></div>'
           + page_frame.CONSOLE_DIALOG_ASSETS
           + '<dialog data-list-review-dialog aria-labelledby="list-review-title">'
           + '<header class="list-review-heading"><h2 id="list-review-title"></h2>'
           + '<button class="list-review-close" type="button" data-close autofocus>Close</button></header>'
           + '<div class="list-table" data-list-linked-overlay hidden></div>'
           + '<div data-list-card-undo aria-live="polite"></div></dialog>'
           + record_table.render_inline_detail())

SCHEDULE_TEMPLATES = schedule_controls.ASSETS + """
<template id="list-repeat-scope">
<dialog class="schedule-dialog" aria-labelledby="list-scope-title">
<h3 id="list-scope-title">Change the repeated item</h3>
<fieldset aria-label="Which runs">
<label data-scope-this><input type="radio" name="scope-choice" value="this"> This run</label>
<label data-scope-following><input type="radio" name="scope-choice" value="following"> This and following runs</label>
<label><input type="radio" name="scope-choice" value="all"> All runs</label>
</fieldset>
<p data-scope-rule hidden>To change the repeat rule, select future runs or all runs.</p>
<p id="list-scope-park" data-scope-park hidden>Parking applies to the item.</p>
<div class="schedule-buttons"><button type="button" data-cancel>Cancel</button>
<button type="button" class="primary" data-done>OK</button></div>
</dialog></template>
"""


VALUE_PICKER_COLORS = console_theme.palette(
    "--value-menu-edge:transparent;--value-active-bg:var(--filter-selected-bg)",
    "--value-menu-edge:var(--ink-2);--value-active-bg:color-mix(in srgb,var(--filter-selected-bg) 70%,var(--card))",
    "--value-menu-edge:transparent;--value-active-bg:var(--filter-selected-bg)",
)

TAG_STYLE = """
.list-filter-line>div{align-items:center;gap:8px}
.list-filter-line [data-picker]{display:flex;align-items:center;gap:6px;max-width:100%;min-width:0}
.list-filter-line label{color:var(--ink-2);font-size:13px;cursor:text}
.list-filter-line [data-picker] input{width:5rem}
.list-filter-line [data-picker]:has([data-value-pill]) input:placeholder-shown:not(:focus){width:1ch}
[data-filter-row="type"] button,[data-filter-row="show"] button{
 box-sizing:border-box;min-height:22px;padding-block:1px;line-height:16px;border-radius:999px}
[data-tag-pending],[data-tag-error]{margin:4px 0 0;font-size:12px}
[data-tag-pending]{color:var(--ink-2)}[data-tag-error]{color:var(--error)}
#list-tag-notices,[data-list-card-undo]{position:fixed;z-index:3;inset:auto 16px 24px;display:grid;justify-items:center;pointer-events:none}
.list-tag-notice{display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px;padding:2px 8px;max-width:100%;
border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font-size:13px;
overflow-wrap:anywhere;pointer-events:auto}
.list-tag-notice button{border:none;background:none;color:var(--accent);font:inherit;cursor:pointer;padding:2px}
[data-title-controls]{display:contents}
[data-title-tail]{display:inline-block;max-width:100%;overflow-wrap:anywhere}
#filter-show-delivered .new-mark[hidden]{display:none}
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
.list-row.open:has([data-open-tag-editor]) [data-tag-editor]{display:none}
[data-tag-editor]:has([data-value-pill]),[data-open-tag-editor]{margin-top:5px}
.list-filter-line [data-value-pill]{border-color:var(--ink-3)}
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
.list-value-picker input:focus{outline:none;caret-animation:manual}
.list-value-picker input:focus::placeholder,.list-value-picker:has([data-value-pill]) input::placeholder{color:transparent}
.list-value-picker:has([data-value-pill]) input:placeholder-shown{width:1ch}
[data-value-choices]{position:fixed;inset:auto;margin:0;box-sizing:border-box;width:212px;
 max-width:var(--value-menu-width);max-height:min(218px,var(--value-menu-height));overflow:auto;overscroll-behavior:contain;
 padding:4px;border:1px solid var(--ink-3);border-radius:8px;background:var(--card);color:var(--ink);
 box-shadow:0 0 0 1px var(--value-menu-edge),0 3px 12px #0004;font-size:13px;scrollbar-width:thin;
 scrollbar-color:var(--ink-3) var(--hover)}
[data-value-choices] [role=option]{display:flex;align-items:baseline;gap:8px;min-height:26px;
 box-sizing:border-box;padding:3px 7px;border-radius:5px;line-height:20px;overflow-wrap:anywhere;cursor:pointer}
[data-value-choices] [role=option] b{margin-inline-start:auto;color:var(--ink-2);font-size:12px;
 font-weight:400;font-variant-numeric:tabular-nums}
[data-value-choices] [aria-selected=true]{background:var(--value-active-bg);color:var(--filter-selected-ink);
 outline:1px solid var(--ink-3);outline-offset:-1px}
[data-value-choices] [aria-selected=true] b{color:inherit}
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
STYLE = (record_table.STYLE + record_table.DATE_TIME_STYLE + '<style>' + DONE_COLORS + VALUE_PICKER_COLORS + TAG_STYLE
         + review_page.QUESTION_COLOR_RULE
         + review_page.SUBMISSION_EVIDENCE_STYLE + review_page.REVIEW_FORM_STYLE + review_page.WAITING_REASON_STYLE + page_frame.UNDO_TOAST_STYLE
         + page_frame.COUNTED_FOLD_STYLE + page_frame.ANSWER_HELP_STYLE + page_frame.NEW_MARK_STYLE) + '''
[data-list-review-dialog]{position:fixed;inset:0;margin:calc(var(--page-window-top,0px) + 16px) auto auto;
width:min(1060px,calc(100% - 48px));
max-width:none;max-height:calc(100dvh - 32px - var(--page-window-top,0px));padding:0;
border:1px solid var(--line);border-radius:12px;
background:var(--card);color:var(--ink);overflow:hidden;box-sizing:border-box;box-shadow:0 8px 32px #0003}
[data-list-review-dialog][open]{display:flex;flex-direction:column}
[data-list-review-dialog]::backdrop{background:rgb(255 255 255 / 8%)}
.list-review-heading{display:flex;flex:none;justify-content:flex-end;padding:8px 20px;border-bottom:1px solid var(--line)}
.list-review-close{flex:none;margin:0;min-height:32px;padding:4px 12px;
font-size:13px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink)}
[data-list-linked-overlay]{min-height:0;overflow:auto;margin:0;border:0;border-radius:0}
[data-list-linked-overlay] [data-list-item]{margin:0}
[data-list-linked-overlay]>[role=status]{margin:0;padding:16px 24px}
.list-review-heading h2{
position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden;white-space:nowrap}
[data-list-linked-overlay]:not([hidden]){flex:0 1 auto}
[data-list-review-dialog] iframe{display:block;width:100%;height:var(--review-card-height,15rem);
min-height:0;border:0}
:root[data-list-review-open]{overflow:hidden}
:root[data-list-card-only],:root[data-list-card-only] body{background:transparent}
:root[data-list-card-only] body{visibility:hidden}
:root[data-list-card-only] [data-list]{display:none}
:root[data-list-card-only] [data-list-review-dialog]{visibility:visible}
:root[data-list-review-fullscreen]{scrollbar-gutter:auto}
[data-list-review-dialog][data-fullscreen]{width:100vw;height:calc(100dvh - var(--page-window-top,0px));border:0;
max-height:none;border-radius:0;margin:var(--page-window-top,0px) 0 0}
[data-list-review-dialog][data-fullscreen] iframe{flex:1;height:0}
[data-list-review-dialog][data-ask-box][open]{display:grid;grid-template-columns:1fr auto auto;gap:12px;align-items:center;
width:min(560px,calc(100% - 24px));height:fit-content;margin:0;padding:16px;border:1px solid var(--line);border-radius:12px}
[data-ask-box] .list-review-heading,[data-ask-box] [data-list-linked-overlay],
[data-ask-box] [data-list-linked-overlay] :has([data-ask-keep]){display:contents!important}
[data-ask-box] [data-list-linked-overlay] :not(:has([data-ask-keep]),[data-ask-keep],[data-ask-keep] *,
[data-ask-keep]~:is(.paste-image-previews,.paste-image-status,.paste-image-errors),
[data-ask-keep]~:is(.paste-image-previews,.paste-image-status,.paste-image-errors) *){display:none!important}
[data-list-review-dialog][data-ask-box] .list-review-heading h2{position:static;order:0;grid-column:1/-1;width:auto;height:auto;margin:0;overflow:visible;clip:auto;clip-path:none;white-space:normal;
font-size:14px;line-height:20px;font-weight:600;color:var(--ink-2)}
[data-list-review-dialog][data-ask-box] textarea[data-ask-keep]{order:1;grid-column:1/-1;box-sizing:border-box;width:100%;min-height:96px;margin:0;padding:12px 14px;
border:1px solid #4a4944;border-radius:8px;background:var(--bg);color:var(--ink)}
[data-ask-box] [data-ask-keep]~:is(.paste-image-previews,.paste-image-status,.paste-image-errors){order:2;grid-column:1/-1;margin:0}
[data-ask-box] [data-send-status][data-ask-keep]{order:3;margin:0}
[data-ask-box] .list-review-close{order:4;grid-column:2}
[data-ask-box] button[data-ask-keep]{order:5;grid-column:3;margin:0}
[data-list-review-dialog][data-ask-box] :is(.list-review-close,button[data-ask-keep]){min-height:36px;padding:4px 14px;font-size:14px;line-height:20px}
[data-ask-box=loading]::before{content:'Loading the item…';color:var(--ink-2)}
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
mark[data-search-match]{background:light-dark(#ffe08a,#ffce66);color:#231600;border-radius:2px}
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
.list-done p:not(.list-done-mark) span:first-child{color:var(--ink-3)}
.list-done .list-done-mark{display:block;margin-bottom:6px}
.list-done-mark span{display:inline-block;padding:1px 8px;border-radius:4px;background:var(--done);color:var(--card);
font-weight:700}
.list-item-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));column-gap:16px}
.list-item-fields section{grid-column:span 2}
.list-field-next_step[data-feedback-pending]{display:none}
@media(min-width:961px) and (max-height:650px){
 .list-item-fields :is(.list-field-next_step,.list-field-done_when){grid-column:auto}
 .list-item-fields h3{margin-top:8px}
}
.list-table .item-url{color:var(--accent);overflow-wrap:anywhere}
.item-links ul{list-style:none;padding:0;margin:0 0 16px}
.item-links li{padding:6px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
.item-links li:first-child{padding-top:0;border-top:0}
.list-panel .list-created{display:block;margin:0 0 5px;font-size:12px;line-height:18px;color:var(--ink-2)}
.list-status-heading{display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:0 12px}
.list-lead-cards:empty{display:none}
.list-panel .list-lead-cards>section,.list-panel [data-unread-replies]>section{margin:12px 0 14px;padding:12px 14px;border:1px solid var(--line);border-left:3px solid var(--accent);
 border-radius:10px;background:var(--card)}
.list-panel .list-lead-cards>section h3:first-child,.list-panel [data-unread-replies]>section h3:first-child{margin-top:0}
.list-lead-cards .list-field-latest_status p{font-size:15px;line-height:1.5;color:var(--ink)}
.list-panel .list-lead-cards>.page-question[data-studio-question-card]{padding-block:12px;border-bottom:1px solid var(--line)}
.list-log-fold>.list-log-panel{contain:none}.list-log-fold>.list-log-panel>h3{display:none}
.list-log-fold .list-log-scroll{max-height:var(--list-log-max-height)}
:is(.list-changes,.list-investigations) .link-table{display:grid;
column-gap:12px;list-style:none;padding:0;margin:0 0 16px;font-size:14px}
.list-changes .link-table{grid-template-columns:minmax(0,1fr) 62px 116px 160px}
.link-table>li{display:grid;grid-column:1/-1;grid-template-columns:subgrid;align-items:center;padding:5px 0;
border-top:1px solid var(--line);overflow-wrap:anywhere}
.link-table>li[hidden]{display:none}
.list-changes .link-table>li.link-head{padding-top:0;border-top:0;font-size:11px;
font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--ink-3)}
.link-table .not-yet{color:var(--ink-3)}
.link-table .list-state{font-size:11px;padding:1px 7px}
.link-table>li>:last-child{justify-self:end}
:is([data-unlink-item],[data-delete-picture]){display:inline-grid;place-items:center;width:26px;height:26px;margin:0;padding:0;border:0;
background:none;color:var(--ink-3);cursor:pointer}
:is([data-unlink-item],[data-delete-picture]) svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
:is([data-unlink-item],[data-delete-picture]):hover{color:#e5675c}
[data-list-waits],[data-start-delay-note]{display:block;font-size:12px;color:var(--ink-3)}
''' + sequence_view.STYLE + '''
:is(.list-changes,.list-investigations){margin-block:16px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
section:is(.list-changes,.list-investigations)>h3{margin-top:0}
section:is(.list-changes,.list-investigations)>:last-child{margin-bottom:0}
.list-panel section.list-investigations{margin-block:16px;padding:7px 14px 4px;border:0}
.list-panel section.list-investigations>h3{line-height:19px;margin-bottom:4px}
.list-investigations .link-table{grid-template-columns:minmax(0,1fr)}
.list-investigations .link-table>li>details{justify-self:stretch}
.list-investigations .investigation-state{margin-inline-start:auto;font-weight:400;white-space:nowrap;align-self:center}
.list-changes .change-empty{margin:0;color:var(--ink-2)}
:is(.list-changes,.list-investigations)>ul>li>details{margin:0;min-width:0}
:is(.list-changes,.list-investigations) summary{display:flex;align-items:baseline;gap:6px;min-height:28px;padding:2px 0;
 box-sizing:border-box;cursor:pointer;font-weight:600;list-style:none;overflow-wrap:anywhere}
.list-changes .change-feedback{display:block;color:var(--ink-3)}
.list-changes .change-closed{color:var(--ink-3)}
:is(.list-changes,.list-investigations) summary::-webkit-details-marker{display:none}
:is(.list-changes,.list-investigations) details[open]>summary .list-chevron{transform:rotate(90deg)}
.list-changes summary{flex-wrap:wrap}
.list-changes summary .list-chevron+span{flex:1 1 min(10em,80%)}
.list-changes summary [data-new-answer]{white-space:nowrap;font-weight:400;margin-inline-start:auto}
.list-changes summary [data-new-answer]::before{content:'';display:inline-block;width:8px;height:8px;
 border-radius:50%;background:currentColor;margin-inline-end:5px}
.list-changes .link-table>li>:is([data-change-card],.change-notice,section){grid-column:1/-1;justify-self:stretch}
.list-changes .link-table>li:has(>details:not([open]))>[data-change-card]{display:none}
.list-changes .link-head>:last-child{justify-self:start}
.change-verdicts{display:flex;flex-wrap:wrap;align-items:center;justify-self:start;gap:5px}
.change-verdict-text{flex:0 0 100%;min-inline-size:0}
.change-verdict-choice{position:relative;display:inline-flex}
.change-verdicts button{display:grid;place-items:center;width:30px;min-height:28px;margin:0;padding:0;
 border:1px solid transparent;border-radius:5px;background:none;color:var(--ink-3);cursor:pointer}
.change-verdicts button svg{width:18px;height:18px}
.change-verdicts button:hover:not([aria-disabled=true],:disabled),.change-verdicts button:focus-visible{
 border-color:var(--line);background:var(--hover)}
.change-verdicts button:is([aria-disabled=true],:disabled){cursor:default}
.change-verdicts [aria-pressed=true][data-change-verdict=works]{color:light-dark(#067847,#34bd91)}
.change-verdicts [aria-pressed=true][data-change-verdict="not works"]{color:light-dark(#b5222b,#ff747b)}
.change-verdicts [aria-pressed=true][data-change-open=validate]{color:var(--accent)}
.change-verdicts button[aria-pressed=true]{border-color:currentColor}
.change-verdict-tip{display:none;position:absolute;bottom:calc(100% + 4px);right:0;z-index:4;pointer-events:none;
 padding:4px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink);
 font-size:12px;white-space:nowrap;box-shadow:0 3px 12px rgb(0 0 0 / .25)}
.list-changes li:last-child .change-verdict-tip{top:calc(100% + 4px);bottom:auto}
.change-verdict-choice:is(:hover,:focus-within)>.change-verdict-tip{display:block}
@media(pointer:coarse){.change-verdicts button{min-height:44px}}
@media(max-width:640px){.list-changes .link-table{grid-template-columns:minmax(0,1fr)}
 .list-changes .link-table>li.link-head,.link-table>li>:is(.link-main,.link-eta){display:none}
 .change-verdicts{padding-inline-start:14px}
 .change-verdict-text{flex:0 1 auto;padding-inline-start:6px}}
.studio-change-card{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:16px;min-width:0}
.studio-change-card .review-box-meta{display:flex;flex-wrap:wrap;align-items:center;gap:10px;color:var(--ink-3);font-size:13px}
.studio-change-card .change-open{color:var(--warning);border-color:currentColor}
.studio-change-card>.list-log-panel{contain:none;margin-block:14px 8px;min-height:0}
.studio-change-card :is(.review-source,[data-change-exchange] time){color:var(--ink-3);font-size:13px}
.studio-change-card [data-change-exchange]{border-block:1px solid var(--line);padding-block:4px 8px;margin-block:12px}
.studio-change-card [data-review-form]{margin-top:12px}
.review-actions.change-actions{display:grid;gap:8px}
.change-actions .review-action-group>span{display:block;color:var(--ink-3);font-size:11px;text-transform:uppercase}
.change-actions .review-action-group{border:0;padding:0}
.change-actions .review-action-group>div{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px}
.review-actions.change-actions button{font-size:14px;min-height:34px;padding:4px 10px}
.change-notice{display:block;font-size:13px;color:var(--ink-2)}
.item-links .item-link-label{color:var(--accent);font-weight:600;text-decoration:none}
.item-links .item-link-label:is(:hover,:focus-visible){text-decoration:underline}
a:is(.list-top-link,[data-list-linked-card]){color:var(--accent);overflow-wrap:anywhere;text-decoration:underline}
''' + item_links.NUMBER_STYLE + '''
.item-link-field{color:var(--ink-2);margin-inline-start:8px}
.item-link-address{display:block;color:var(--ink-3);font-size:12px;margin-top:2px}
.item-picture-thumbnails{display:flex;gap:8px;margin-top:8px}
.item-picture-thumbnails .change-image{min-width:0}
.picture-delete-slot{position:relative;display:inline-block;width:26px;height:0;margin-inline-start:8px;vertical-align:middle}
.picture-delete-slot>button[data-delete-picture]{position:absolute;transform:translateY(-50%)}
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
.list-toggle[aria-description],[data-feedback-form] button[value="read"][aria-description]{position:relative}
:where(.list-toggle,[data-feedback-form] button[value="read"],[data-delete-picture])[aria-description]:is(:hover,:focus-visible)::after{
 content:attr(aria-description);position:absolute;z-index:var(--list-tooltip-z-index,3);right:0;bottom:calc(100% + 6px);
 white-space:nowrap;padding:6px 8px;background:var(--card);color:var(--ink);
 border:1px solid var(--ink-3);border-radius:6px;font-size:13px;font-weight:normal;pointer-events:none
}
.list-toggle[aria-description]::after{
 right:auto;bottom:auto;inset-inline-start:calc(100% + 6px);inset-block-start:50%;transform:translateY(-50%);
 width:max-content;max-width:calc(100vw - 90px);white-space:normal;box-shadow:0 3px 10px #0006
}
.list-ask{border:1px solid var(--warning);border-radius:8px;padding:12px 14px;margin:0 0 12px}
.list-ask h3{color:var(--warning);margin:0 0 8px}
.list-ask dl{display:grid;grid-template-columns:7.5rem minmax(0,1fr);gap:4px 12px;margin:0 0 10px}
.list-ask dt{color:var(--ink-3)}.list-ask dd{margin:0;overflow-wrap:anywhere}
.list-ask form:not([hidden]){display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px}
.list-ask button:where(:not([name="answer"])){min-height:32px;padding:6px 18px;border:0;border-radius:6px;background:var(--warning);color:#1b1b1b;
font-weight:600;cursor:pointer}
.list-ask small{color:var(--ink-3)}.list-ask [data-save-wait]{width:100%}
.list-go-sent{margin:0 0 12px;padding:10px 14px;border-left:3px solid var(--done);border-radius:4px;background:var(--done-bg);
overflow-wrap:anywhere}
.list-go-sent b{color:var(--done)}
.list-parking-actions{display:flex;gap:inherit;margin-inline-start:auto}
.list-table [data-parked]:not([data-parked="false"]) [data-list-check]{display:none}
.list-table .list-row.open :is([data-parked-note],[data-scheduled-note],[data-start-delay-note]){display:none}
.list-state.scheduled{color:light-dark(#12666d,#62d7dd);background:light-dark(#e7f7f8,#103238)}
.list-type{display:inline-flex;vertical-align:-3px;margin-inline-end:6px}.list-type svg{width:16px;height:16px}
.list-type-chip{display:inline-flex;vertical-align:-3px;margin-inline-end:5px}.list-type-chip svg{width:15px;height:15px}
[data-filter-row] button[aria-pressed=true] .list-type-chip{color:currentColor!important}
.list-state.state-new{color:light-dark(#4f4f4f,#d2d2d2);background:light-dark(#f0f0f0,rgb(255 255 255/.06))}
.list-state.state-working{color:light-dark(#1f5fae,#5aa8ff);background:light-dark(#e8f1fd,rgb(90 168 255/.13))}
.list-state.state-needs-me{color:light-dark(#835600,#edc46d);background:light-dark(#fdf3dc,rgb(237 196 109/.15))}
.list-table small[data-late-reason]{color:var(--warning)}
.list-state-note{display:block;font-weight:600}
.list-state-note[hidden]{display:none}
.list-state-note.state-blocked{color:light-dark(#b42323,#ff7070)}
.list-state-note.state-needs-me{color:light-dark(#835600,#edc46d)}
.list-state.state-blocked{color:light-dark(#b42323,#ff7070);background:light-dark(#fde8e8,rgb(255 112 112/.13))}
.list-state[data-question-late]{margin-left:4px}
.list-state.state-paused{color:light-dark(#5b3fb0,#b49cff);background:light-dark(#efeafd,rgb(180 156 255/.13))}
.list-state.state-answered{color:light-dark(#6a45c2,#af90ed);background:light-dark(#f1ecfd,rgb(175 144 237/.15))}
.list-state.state-delivered{color:light-dark(#1d7a3c,#6fd08c);background:light-dark(#e5f6ea,rgb(111 208 140/.13))}
.list-state.state-closed{color:light-dark(#767676,#8c8c8c);background:transparent}
.list-park [data-later-menu]{max-height:calc(100dvh - 32px);overflow:auto;
 transform:translate(var(--list-picker-x,0px),var(--list-picker-y,0px))}
.list-park [data-later-menu] [data-later-preset]{display:block;width:calc(100% - 12px);margin:6px 6px 4px}
.list-park [data-later-custom]:not([hidden]){display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:6px 12px;align-items:start}
.list-park[data-park-only] [data-later-custom]:not([hidden]){grid-template-columns:minmax(0,1fr)}
.list-park [data-later-custom][data-schedule-picker]:not([hidden]){width:min(390px,calc(100vw - 54px));grid-template-columns:minmax(0,1fr);gap:12px}
.list-park .later-save{grid-column:1 / -1}
.list-table [data-state="Scheduled"] .list-eta-text{white-space:normal;overflow:visible}
.list-schedule-fields{display:grid;gap:6px;min-width:0}
.list-schedule-fields small{color:var(--ink-2);contain:inline-size;overflow-wrap:anywhere}
.list-schedule-fields textarea{width:100%;box-sizing:border-box;margin:0;resize:vertical}
@media(max-width:1100px){
 .list-park [data-later-custom]:not([hidden]){grid-template-columns:minmax(0,1fr)}
}
@media(max-width:620px){
 .list-park [data-later-menu]{position:fixed;inset:16px auto auto 16px;max-width:calc(100% - 32px);transform:none}
 .list-parking-actions{flex-wrap:wrap;justify-content:flex-end}
}
.list-table[data-park-overflow],.list-table tbody[data-park-overflow]{overflow:visible}
.list-tell{display:flex;justify-content:flex-end;align-items:center;gap:10px;flex-wrap:wrap}
.work-item-menu>[role=menu]{position:fixed;inset:auto;margin:0;box-sizing:border-box;width:min(344px,calc(100% - 16px));
 overflow:auto;padding:6px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);box-shadow:0 6px 20px #0006}
.work-item-menu>[role=menu] p{margin:4px 8px 6px;color:var(--ink-2);font-size:13px}
.work-item-menu [role=menuitem]{display:grid;grid-template-columns:110px 1fr;gap:8px;width:100%;padding:7px 8px;border:0;border-radius:5px;background:transparent;color:inherit;font:inherit;text-align:left;cursor:pointer}
.work-item-menu [role=menuitem]:where(:enabled):is(:hover,:focus-visible){background:color-mix(in srgb,var(--ink) 8%,transparent)}
.work-item-menu [role=menuitem] b{font-weight:600}
.work-item-menu [role=menuitem] span{color:var(--ink-2)}
.work-item-menu [data-task-choice][aria-expanded=true]{background:color-mix(in srgb,var(--accent) 16%,transparent)}
.work-item-menu [data-task-choice][aria-expanded=true] b{color:var(--accent)}
[data-task-assignment]{padding:10px 8px 4px}
[data-task-assignment] .page-state-box{padding:10px;margin:0}
.work-item-menu :is(#review-new-item,[data-task-assignment]) button[type=submit]{display:block;margin:10px 0 0 auto;padding:7px 14px;border-radius:6px;font-weight:600}
[data-task-assignment] .route-assignees:has([data-assignee-personnel]:not([hidden])){max-width:calc(100% + 32px)}
.list-tell [data-send-status]{margin-left:0}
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
.list-log>li.log-unread{grid-template-columns:130px minmax(0,1fr) auto}
.list-log .log-unread-tag{align-self:start;font-size:11px;padding:1px 7px}
.list-log .log-evidence{margin:0}
.list-log .log-evidence summary{min-height:24px}
.list-log .log-evidence div{white-space:pre-wrap}
.page-question p{white-space:pre-wrap;overflow-wrap:anywhere}
.page-question time{color:var(--ink-3);font-size:13px}
.page-question[data-studio-question-card]{padding-block:8px 16px;border-bottom:1px solid var(--line)}
[data-studio-question-card] [data-review-form]{margin-top:12px}
.review-actions.inline-actions{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.review-actions.inline-actions>.later-menu{margin-inline-start:auto}
[data-studio-question-card] [data-review-body] h2{font-size:14px;margin:12px 0 4px}
[data-studio-question-card] .question-choices{display:grid;gap:4px;border:0;margin:12px 0;padding:0}
[data-studio-question-card] .question-choices label{display:flex;gap:8px;align-items:baseline}
.list-table small[data-new-answer]{color:var(--accent)}
.page-question .question-unread{margin-inline-start:6px;color:var(--accent);text-transform:none}
.list-panel:has([data-waiting-note]:not([hidden])){min-height:12rem}
.list-panel [data-waiting-note]{margin-top:16px}
.list-panel [data-closed-note]{margin-top:16px;color:var(--ink-2)}
.list-table td:is([data-label="Item"],[data-label="State"]){color:var(--ink)}
.list-table td[data-label="Producer"],.list-table td[data-label="ETA"]{color:var(--ink-2)}
.list-table td[data-label="Next step"]{color:var(--ink-2);text-align:left}
.list-eta{display:block;position:relative;min-width:0}
.list-eta-text{display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.list-eta:focus-visible{outline:2px solid currentColor;outline-offset:2px}
.list-eta-full{display:none;position:absolute;inset-block-start:calc(100% + 4px);inset-inline-end:0;z-index:5;
width:max-content;max-width:min(28rem,calc(100vw - 4rem));padding:6px 8px;background:var(--card);
border:1px solid var(--line);border-radius:6px;overflow-wrap:anywhere}
.list-eta:focus-visible .list-eta-full{display:block}
/* List 1088: the approved Studio design of the List rows and the open item. */
.list-rank-column{width:76px}
.list-table td[data-list-rank]{font-variant-numeric:tabular-nums}
.list-producer-column{width:80px}.list-state-column{width:14%}.list-eta-column{width:103px}
@media(min-width:961px){
.list-number-column{width:70px}
.list-state-column{width:var(--list-state-width,14%)}.list-next-step-column{width:var(--list-next-width,21%)}
.list-table th,.list-table th button{font-size:13px;font-weight:600;color:var(--ink-2);text-transform:none;letter-spacing:0}
.list-table thead th:not(:has(button)){padding:0 8px;vertical-align:middle}
}''' + record_table.ITEM_VIEW_STYLE + for_you_page.STOPS_STYLE + needs_me_items.STYLE + waiting_presses.STYLE + '''
[data-answer-notice]{margin:8px 0 0;overflow-wrap:anywhere}
.go-failure{color:var(--error)}
[data-stops-now]:not([hidden]):has([data-action]:not([hidden])) + [data-waits-heading]:not([hidden])
 + .list-table :is([data-empty-result],[data-empty]){display:none}
.wait-item .for-you-notice[role=status]{color:var(--ink)}
.list-eta-text b{display:block;font-weight:400}
.list-eta-text small{display:block;margin-top:0;font-size:12px;line-height:17px;color:var(--ink-3)}
.list-eta.warning .list-eta-text small{color:var(--warning)}
.list-panel .list-lead-cards>section,.list-panel [data-unread-replies]>section{border:1px solid var(--line);border-radius:10px;background:var(--card)}
.list-panel .list-lead-cards>.list-field-latest_status{padding:13px 16px 15px;border-color:color-mix(in srgb,var(--accent) 38%,var(--line));
 background:color-mix(in srgb,var(--accent) 9%,var(--card))}
.list-panel .list-lead-cards>.list-field-latest_status h3{margin:0 0 5px;font-size:13px;line-height:19px;color:var(--working,#5aa8ff)}
.list-panel-column .description-box{padding:0;border:0;border-radius:0}
.list-changes .link-table>li.link-head{font-size:12px;font-weight:400;letter-spacing:0;
 text-transform:none;color:var(--ink-3);padding:2px 0 7px}
.link-table .link-eta{font-size:13px;line-height:17px;color:var(--ink-2);white-space:nowrap}
.list-composer{border:1px solid #4a4944;border-radius:10px;background:var(--card);overflow:visible}
[data-agent-reply] textarea{width:100%;box-sizing:border-box;padding:12px 14px}
[data-feedback-form] .list-composer textarea{display:block;width:100%;min-height:92px;margin:0;padding:12px 14px;border:0;
 border-radius:10px 10px 0 0;background:transparent;font-size:15px;line-height:23px;outline:0}
.list-composer :is(.paste-image-previews,.paste-image-status){margin:0 14px 8px}
.list-composer .paste-image-errors>div{margin:0 14px 8px}
.list-composer>[data-save-wait]{margin:0 14px 8px}
[data-feedback-form][data-saved-answer] [data-save-wait]{display:none}
.list-composer-bar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:8px;border-top:1px solid var(--line);
 border-radius:0 0 10px 10px;background:light-dark(#f4f3f0,#1f1f1d)}
.list-composer-bar .list-actions{margin:0;gap:8px}
.list-composer-bar .list-parking-actions{align-items:center;margin:0;padding-left:14px;border-left:1px solid var(--line)}
.list-composer-bar .list-parking-actions:not(:has(>:not([hidden]))){display:none}
.list-composer-bar .list-parking-actions:first-child{padding-left:0;border-left:0}
.list-composer-bar [data-parked-detail]{margin:0 2px 0 0;font-size:13px;color:var(--ink-2);white-space:nowrap}
.list-composer-bar .list-tell{margin-left:auto;gap:8px}
[data-feedback-form] .list-composer-bar :is(button,[data-later-toggle]){min-height:32px;padding:0 12px;border-radius:8px;
 font-size:14px;font-weight:500}
[data-agent-reply] button:not([data-suggested],[data-answer="words"]),
[data-feedback-form] .list-composer-bar :is(.list-actions,.list-parking-actions)>button,
[data-feedback-form]:where(:not([data-closed-actions])) .list-repair-actions>button,
[data-waiting-actions]:where(:not([data-closed-actions])) :is(.list-actions,.list-parking-actions)>button,
[data-feedback-form] .list-park [data-later-toggle],
[data-feedback-form] .list-tell>button[value="read"]{
 border-color:var(--ink-3);background:color-mix(in srgb,var(--ink) 14%,transparent);color:var(--ink);font-weight:600}
[data-agent-reply] button{border-width:1px;border-style:solid}
[data-agent-reply] button:is([data-suggested],[data-answer="words"]),.list-tell [value="tell"],[data-feedback-form] :is(.list-actions,.list-tell)>button[data-suggested]{
 border-color:var(--filled-accent);background:var(--filled-accent);color:var(--filled-accent-ink)}
.list-composer-bar .list-tell [value="question"]{border:1px solid #55534d;background:var(--hover);color:var(--ink)}
.list-composer-bar .list-tell [value="tell"]{font-weight:600}
.list-panel-column [data-feedback-form]{margin-top:18px;padding-top:0;border-top:0}
.list-panel .list-lead-cards>section>:last-child,.list-panel [data-unread-replies]>section>:last-child{margin-bottom:0}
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
.list-table .list-row td:is([data-label="Item"],[data-label="State"])::before{content:none}
.list-table [data-keeper-produces=true] .list-row td[data-label="Producer"]{display:none}
.list-table .list-row td[data-list-rank]:empty{display:none}
.list-table .list-row td[data-label="ETA"]{display:flex;gap:4px}
.list-eta-text{white-space:normal;overflow:visible}
.list-table .list-row td:is([data-list-rank],[data-label="Producer"],[data-label="ETA"],[data-label="Next step"])::before{
content:attr(data-label) ': ';color:var(--ink-3)}
.list-table .list-row td[data-label="Producer"]::before{color:var(--producer-label-color,var(--ink-3))}
}
</style>'''

MOCKUP_STYLE = """<style>
.list-state:has(+ .list-step){margin-inline-end:7px}
.list-step{font-size:12px;color:var(--ink-3)}
[data-feedback-form] .record-filter-row:has(.mockup-setting):not([hidden]){display:flex;align-items:center;gap:14px;margin:0 0 14px}
[data-feedback-form] .record-filter-row:has(.mockup-setting)>span{text-transform:uppercase;font-size:11px}
[data-feedback-form] .mockup-setting{gap:8px}
[data-feedback-form] .mockup-setting button{font:inherit;font-size:14px;min-height:32px;padding:4px 14px;
border-radius:999px;border:1px solid var(--line);color:var(--ink-2);background:transparent}
[data-feedback-form] .mockup-setting button[aria-pressed=true]{background:var(--filter-selected-bg);
border-color:var(--filter-selected-bg);color:var(--filter-selected-ink)}
</style>"""


TAG_SCRIPT = r"""
const undoNotices=document.querySelector('#list-tag-notices');
const tagDrafts=new Map(),tagErrors=new Map(),tagSaves=new Map(),undoItems=new Map();
const tagRequests=new Map();
let tagCatalog=new Set(),tagCounts=new Map(),selectedTags=[];
let savedTagFilter='',savedTagSelection=[];
const tagControlOrSurrogate=/[\p{Cc}\p{Cs}]/u;
function listTagSelection(value){
 if(value===savedTagFilter) return savedTagSelection;
 savedTagFilter=value;
 try{
  const tags=JSON.parse(value || '[]');
  // An old link can name '#gpuhana'; a tag name has no '#' now (List 2517).
  savedTagSelection=Array.isArray(tags) ? [...new Set(tags.filter(tag=>typeof tag==='string' &&
   !tagControlOrSurrogate.test(tag)).map(tag=>tag.replace(/^#+/,'')).filter(Boolean))] : [];
 }catch{savedTagSelection=[];}
 return savedTagSelection;
}
function listTags(item){return item?.dataset.tags ? JSON.parse(item.dataset.tags) : [];}
function showListTagSelection(active,rows,matches){
 selectedTags=listTagSelection(active.filters.tag);
 tagCatalog=new Set();tagCounts=new Map();
 for(const row of rows){
  const tags=listTags(row),included=matches(row,active);
  for(const tag of tags){
   tagCatalog.add(tag);
   if(included) tagCounts.set(tag,(tagCounts.get(tag) ?? 0)+1);
  }
 }
}
function setListTagSelection(tags){
 const control=content.querySelector('#list-tag > [data-tag-chip]');
 control.dataset.tagChip=tags.length ? JSON.stringify(tags) : '';
 control.click();
}
function normalizeListTag(value){return value.trim().toLowerCase().replace(/\s+/g,' ').replace(/^#+ ?/,'');}
const tagChoice=value=>({value,label:value});
const tagPill=value=>({value,label:'#'+value});
const valuePickerTemplate=document.querySelector('#list-value-picker').content;
const valueTextWidth=document.createElement('canvas').getContext('2d');
let activeValueChoices=null;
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
 const card=input.closest('[data-list-item]')?.getBoundingClientRect();
 const left=Math.max(8,card?.left ?? 0),right=Math.min(viewport.clientWidth-8,card?.right ?? Infinity);
 valueTextWidth.font=style.font;
 const prefix=input.value.slice(0,input.selectionEnd);
 const caret=rect.left+parseFloat(style.paddingInlineStart)+valueTextWidth.measureText(prefix).width-input.scrollLeft;
 const top=rect.bottom+4,bottom=rect.top-4;
 const cardTop=card && card.top<=bottom-36 ? Math.max(8,card.top) : 8;
 const below=viewport.clientHeight-top-8,above=bottom-cardTop;
 const flip=below<36 && above>below;
 menu.style.setProperty('--value-menu-height',Math.max(0,flip ? above : below)+'px');
 menu.style.setProperty('--value-menu-width',Math.max(0,right-left)+'px');
 const box=menu.getBoundingClientRect();
 menu.style.left=Math.max(left,Math.min(caret,rect.right,right-box.width))+'px';
 menu.style.top=(flip ? bottom-box.height : top)+'px';
}
function repositionValueChoices(event){
 const menu=activeValueChoices;
 if(menu?.isConnected && menu!==event.target) placeValueChoices(menu);
}
document.addEventListener('scroll',repositionValueChoices,true);
addEventListener('resize',repositionValueChoices);
document.addEventListener('pointerdown',event=>{
 const menu=activeValueChoices;
 if(menu && !menu.parentElement.contains(event.target)) menu.previousElementSibling.closeValueChoices();
},true);
document.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || event.isComposing || !event.target.matches('.list-value-picker input')) return;
 const menu=event.target.nextElementSibling;
 if(!menu.matches(':popover-open')) return;
 event.preventDefault();event.stopPropagation();
 event.target.closeValueChoices();
},true);

function drawValuePills(pills,choices){
 const previous=[...pills.children];
 if(choices.length===previous.length && choices.every(({value,label},index)=>
    previous[index].dataset.valuePill===value && previous[index].firstElementChild.textContent===label)) return;
 pills.replaceChildren(...choices.map(({value,label})=>{
  const pill=valuePickerTemplate.querySelector('[data-value-pill]').cloneNode(true);
  pill.dataset.valuePill=value;pill.firstElementChild.textContent=label;
  pill.lastElementChild.setAttribute('aria-label','Remove '+label);
  return pill;
 }));
}
function bindValuePicker(field,{label,id,mode,values,selected,change,create,writeText,keepOpen=false,filter=false,compareChoices}){
 const pills=field.querySelector('[data-value-pills]'),input=pills.nextElementSibling;
 const remove=value=>{
  const next=selected().filter(choice=>choice.value!==value);
  change(next);
 };
 field.addEventListener('click',event=>{
  const button=event.target.closest('[data-value-pill] button');
  if(!button) return;
  event.stopPropagation();
  const focused=document.activeElement===button;
  const index=[...pills.children].indexOf(button.parentElement);
  if(input) input.focus({preventScroll:true});
  remove(button.parentElement.dataset.valuePill);
  if(input) suggest();
  else if(focused){
   const next=pills.children[Math.min(index,pills.children.length-1)]?.lastElementChild;
   (next ?? field.closest('[data-list-item]').querySelector('.list-toggle')).focus({preventScroll:true});
  }
 });
 if(!input) return;
 const menu=input.nextElementSibling;
 input.id=id;menu.id=id+'-choices';
 input.setAttribute('aria-label',label);
 input.setAttribute('aria-controls',menu.id);
 menu.setAttribute('aria-label',label);
 const shown=()=>menu.matches(':popover-open');
 // A null index requires a new choice after the highlighted choice disappears.
 let options=[],active;
 const hide=()=>{
  menu.hidePopover();
  if(activeValueChoices===menu) activeValueChoices=null;
  input.setAttribute('aria-expanded','false');
  input.removeAttribute('aria-activedescendant');
 };
 input.closeValueChoices=hide;
 const highlight=(index,scroll=false)=>{
  const current=menu.children[index];
  menu.children[active]?.setAttribute('aria-selected','false');
  active=index;
  if(!current){
   input.removeAttribute('aria-activedescendant');
   return;
  }
  current.setAttribute('aria-selected','true');
  input.setAttribute('aria-activedescendant',current.id);
  if(scroll) current.scrollIntoView({block:'nearest'});
 };
 const menuState=()=>{
  const current=options[active];
  return {open:shown(),highlighted:current?.choice.value,createsTag:current?.createsTag,scrollTop:menu.scrollTop};
 };
 const suggest=state=>{
  const query=input.value.trim();
  const chosen=new Set(selected().map(choice=>choice.value));
  options=values().filter(choice=>!chosen.has(choice.value))
   .map(choice=>({choice,match:matchPickerValue(choice.label,query)}))
   .filter(option=>option.match)
   .sort((one,two)=>one.match.rank-two.match.rank || compareChoices?.(one.choice,two.choice) ||
    one.choice.label.localeCompare(two.choice.label));
  const addition=create?.(input.value);
  if(addition) options.push({choice:addition,match:{marks:new Set()},createsTag:true});
  const nodes=options.map(({choice,match},index)=>{
   const option=document.createElement('div');
   option.role='option';option.id=menu.id+'-'+index;
   option.dataset.valueOption=choice.value;
   option.setAttribute('aria-selected','false');
   const label=document.createElement('span');
   [...choice.label].forEach((letter,offset)=>{
    if(!match.marks.has(offset)){label.append(letter);return;}
    const mark=document.createElement('mark');mark.textContent=letter;label.append(mark);
   });
   option.append(label);
   if(choice.count!==undefined){
    const count=document.createElement('b');count.textContent=choice.count;option.append(count);
   }
   return option;
  });
  menu.replaceChildren(...nodes);
  if(!nodes.length){
   highlight(state ? null : undefined);
   hide();
   return;
  }
  if(!shown()) menu.showPopover();
  activeValueChoices=menu;
  input.setAttribute('aria-expanded','true');
  placeValueChoices(menu);
  menu.scrollTop=state?.scrollTop ?? 0;
  const index=state ? options.findIndex(option=>option.choice.value===state.highlighted &&
   option.createsTag===state.createsTag) : 0;
  highlight(index<0 ? null : index,true);
 };
 const select=choice=>{
  const next=mode==='one' ? [choice] : [...selected(),choice];
  const query=input.value;
  input.value='';writeText?.('');
  hide();
  change(next,query);
  input.focus({preventScroll:true});
  if(keepOpen) suggest();
 };
 field.addEventListener('mousedown',event=>{
  if(event.target.closest('[data-value-pill] button,[role=option]')) event.preventDefault();
 });
 field.addEventListener('click',event=>{
  const option=event.target.closest('[data-value-option]');
  if(option) select(options[[...menu.children].indexOf(option)].choice);
 });
 menu.addEventListener('pointermove',event=>{
  const option=event.target.closest('[data-value-option]');
  if(option && option!==menu.children[active]) highlight([...menu.children].indexOf(option));
 });
 input.addEventListener('input',()=>{writeText?.(input.value);suggest();});
 const openChoices=()=>suggest();
 input.addEventListener('focus',openChoices);
 input.addEventListener('blur',()=>{
  if(filter) input.value='';
  hide();
 });
 input.openChoicesState=()=>shown() || active===null ? menuState() : null;
 input.focusValuePicker=state=>{
  input.removeEventListener('focus',openChoices);
  input.focus({preventScroll:true});
  input.addEventListener('focus',openChoices);
  if(state?.open) suggest(state);
  else if(state) active=null;
 };
 input.addEventListener('click',()=>{if(!shown()) suggest();else placeValueChoices(menu);});
 input.addEventListener('keyup',event=>{
  if(shown() && ['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) placeValueChoices(menu);
 });
 input.addEventListener('keydown',event=>{
  if(event.isComposing) return;
  if(event.key==='ArrowDown' || event.key==='ArrowUp'){
   event.preventDefault();
   if(!shown()) suggest();
   else highlight(Math.max(0,Math.min(options.length-1,(active ?? -1)+(event.key==='ArrowDown' ? 1 : -1))),true);
  }
  if(event.key==='Backspace' && !input.value && !event.repeat){
   const last=selected().at(-1);
   if(last){event.preventDefault();remove(last.value);suggest();}
  }
  if(event.key==='Enter'){
   event.preventDefault();
   if(active===null) return;
   if(!shown() && input.value) suggest();
   if(shown()) select(options[active].choice);
   else if(create && input.value) select({value:input.value});
  }
 });
 return (text=input.value)=>{
  const textChanged=input.value!==text;
  if(textChanged) input.value=text;
  drawValuePills(pills,selected());
  if(textChanged && document.activeElement===input && (filter || shown())) suggest();
  else if(shown()){
   if(filter) suggest(menuState());
   else placeValueChoices(menu);
  }
 };
}
let drawOwnerFilter,drawTagFilter;
const ownerButtons=()=>filterControl.buttons(filterControl.row(content,'owner'));
function ownerPickerChoice(button){
 const label=[...button.childNodes].filter(node=>node.nodeName!=='B').map(node=>node.textContent).join('').trim();
 return {value:button.dataset.filterValue,label,count:button.dataset.filterCount};
}
function bindFilterPickers(){
 const owner=content.querySelector('[data-picker="owner"] .list-value-picker');
 const tags=content.querySelector('[data-picker="tag"] .list-value-picker');
 drawOwnerFilter=bindValuePicker(owner,{
  label:'Filter by owner',id:'list-owner-type',mode:'one',filter:true,
  values:()=>ownerButtons().filter(button=>!button.hidden && button.dataset.filterValue!=='all').map(ownerPickerChoice),
  selected:()=>ownerButtons().filter(button=>button.dataset.filterValue!=='all' &&
   button.getAttribute('aria-pressed')==='true').map(ownerPickerChoice),
  change:([choice])=>ownerButtons().find(button=>button.dataset.filterValue===(choice?.value ?? 'all')).click(),
 });
 drawTagFilter=bindValuePicker(tags,{
  label:'Filter by tags',id:'list-tag-search',mode:'many',keepOpen:true,filter:true,
  compareChoices:(one,two)=>two.count-one.count,
  values:()=>[...tagCatalog].map(value=>({...tagChoice(value),count:tagCounts.get(value) ?? 0})),
  selected:()=>selectedTags.map(tagPill),
  change:choices=>setListTagSelection(choices.map(choice=>choice.value)),
 });
}
const boundRowTagFields=new WeakSet();
document.addEventListener('click',event=>{
 const field=event.target.closest('[data-tag-editor] [data-value-pill] button')?.closest('.list-value-picker');
 if(!field || boundRowTagFields.has(field)) return;
 const item=field.closest('[data-list-item]'),key=item.dataset.key;
 boundRowTagFields.add(field);
 bindValuePicker(field,{
  selected:()=>pendingTags(key,item).map(tagPill),
  change:next=>removeItemTag(key,item,next),
 });
},true);
function listTagEditor(item){return item?.querySelector('.list-row [data-tag-editor]');}
/** Give the signed request on the page with the replies that the item shows now. */
function shownRequest(key,item){
 const row=rowIn(content,key);
 const form=[item,row].map(shown=>recordDetails(shown)?.querySelector('[data-feedback-form]')).find(Boolean);
 if(form) return form.signedRequest ??
  {request:form.elements.request.value,token:form.elements.token.value,change_read:form.elements.change_read?.value ?? ''};
 if(row?.dataset.titleRequest)
  return {request:row.dataset.titleRequest,token:row.dataset.titleToken,change_read:row.dataset.changeRead ?? ''};
}
/** Give the signed request of an edit. An edit also reads the answers of the linked Changes that the item shows. */
function editRequest(key,{request,token}){
 const shown=shownRequest(key);
 return shown?.change_read ? shown : {request,token};
}
function tagRequest(key,keeper,id,item){
 const shown=shownRequest(key,item);
 if(shown) return shown;
 if(!tagRequests.has(key)){
  const query=new URLSearchParams({'tag-fields':id,keeper});
  tagRequests.set(key,fetch(location.pathname+'?'+query,{cache:'no-store',signal:listRequestSignal()})
   .then(response=>{
    if(!response.ok) throw new Error('Could not prepare the tag edit.');
    return response.json();
   }).catch(error=>{tagRequests.delete(key);throw error;}));
 }
 return tagRequests.get(key);
}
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
 const failure=tagErrors.get(key);
 const error=failure?.hiddenMessage && editor.hasAttribute('data-tag-editor') ? '' : failure?.message ?? '';
 const count=tagSaves.get(key)?.edits.length ?? 0;
 status.textContent=error;
 status.hidden=!error;
 pending.textContent=count===1 ? 'Saving tag…' : count ? count+' tag edits pending.' : '';
 pending.hidden=!count;
}
function tagRows(key){
 const overlay=activeListCard()?.item;
 return [rowIn(content,key),overlay?.dataset.key===key ? overlay : null].filter(Boolean);
}
function syncTagEditors(key){
 for(const item of tagRows(key)){
  const rowEditor=listTagEditor(item);
  showTagEditorStatus(key,rowEditor);
  drawValuePills(rowEditor.querySelector('[data-value-pills]'),pendingTags(key,item).map(tagPill));
  const editor=item.querySelector('[data-open-tag-editor]');
  if(editor){
   showTagEditorStatus(key,editor);
   editor.drawTags(tagDrafts.get(key)?.text ?? '');
  }
 }
}
function removeItemTag(key,item,next){
 const removed=pendingTags(key,item).find(tag=>!next.some(choice=>choice.value===tag));
 if(removed!==undefined) void queueTagSave(key,'remove-tag',removed);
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
 const selected=()=>pendingTags(key,item).map(tagPill);
 input.placeholder='+ tag';
 input.value=tagDrafts.get(key)?.text ?? '';
 const status=editor.querySelector('[data-tag-error]'),pending=editor.querySelector('[data-tag-pending]');
 status.id=id+'-error';pending.id=id+'-pending';
 input.setAttribute('aria-describedby',status.id+' '+pending.id);
 editor.prepend(field);cell.append(editor);
 editor.addEventListener('click',event=>event.stopPropagation());
 editor.drawTags=bindValuePicker(field,{
  label:'Edit item tags',id,mode:'many',values:()=>[...tagCatalog].map(tagChoice),selected,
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
   else removeItemTag(key,item,next);
  },
  writeText:text=>{
   tagDrafts.set(key,{text});
   if(tagErrors.delete(key)) tableView.showHiddenActionResults();
   showTagEditorStatus(key,editor);
  },
 });
 showTagEditorStatus(key,editor);
 editor.drawTags();
}
function updateListTags(item,tags){
 if(tags.length) item.dataset.tags=JSON.stringify(tags);
 else delete item.dataset.tags;
}
function placeChoiceFailure(row,message){
 if(!row) return;
 const state=row.querySelector('.list-row [data-label="State"]');
 if(!state) return;
 const card=activeListCard()?.item;
 const dialog=card?.dataset.key===row.dataset.key ? recordDetails(card) : null;
 const source=state.querySelector('[data-choice-failure]');
 if(message===undefined) message=source?.textContent ?? '';
 for(const host of [row,dialog]) host?.querySelector('[data-choice-alert]')?.remove();
 if(!message){source?.remove();return;}
 const line=source ?? document.createElement('small');
 line.dataset.choiceFailure='';
 line.setAttribute('role','alert');
 line.textContent=message;
 if(!source) state.append(line);
 const detail=dialog ?? (recordIsOpen(row) ? recordDetails(row) : null);
 const target=detail?.querySelector('[data-feedback-form]') ??
  (!waitsHeading().hidden && row.querySelector('.wait-item'));
 line.hidden=Boolean(target);
 if(target){
  const copy=document.createElement('p');
  copy.dataset.choiceAlert='';
  copy.setAttribute('role','alert');
  copy.textContent=message;
  target.append(copy);
 }
}
// These people get their last missing message when the words of this record arrive.
const reachedPeople=record=>(record?.failed ?? []).filter(name=>!record.preview?.still_missing?.includes(name));
// A person leaves "Not sent to" while the page sends the words again.
function missingPeople(row){
 const missing=new Set(JSON.parse(row.querySelector('[data-choice-failure]')?.dataset.missing ?? '[]'));
 const records=[...(unresolvedActionWords.get(row.dataset.key)?.values() ?? [])].filter(record=>!record.go);
 for(const record of records) if(record.sending) for(const name of reachedPeople(record)) missing.delete(name);
 for(const {sending,failed} of records) if(!sending) for(const name of failed ?? []) missing.add(name);
 return [...missing];
}
function placeMissingPeople(row){
 const missing=missingPeople(row);
 placeChoiceFailure(row,missing.length ? 'Not sent to '+missing.join(', ')+'.' : '');
}
// The saved row still names the people of these words until the next page refresh.
function dropMissingPeople(key,delivered=[]){
 const line=rowIn(content,key)?.querySelector('[data-choice-failure]');
 if(line?.dataset.missing) line.dataset.missing=JSON.stringify(JSON.parse(line.dataset.missing).filter(name=>!delivered.includes(name)));
}
function placeListNotices(){
 for(const line of content.querySelectorAll('[data-choice-failure]')){
  const row=line.closest('[data-list-item]');
  if(row && line.dataset.missing) placeMissingPeople(row);else placeChoiceFailure(row);
 }
 for(const key of answerNotices.keys()) placeAnswerNotice(key);
 for(const [notice,{key,fixed}] of undoItems){
  const place=fixed && activeListCard()?.item?.dataset.key===key
   ? reviewDialog.querySelector('[data-list-card-undo]') : undoNotices;
  if(notice.parentNode!==place) place.append(notice);
 }
}
function offerListUndo({key,fixed=false,text,ariaLabel,restore,failure,ended}){
 const duration=Number(content.dataset.tagUndoSeconds)*1000;
 if(!duration) return;
 const notice=document.createElement('div'),label=document.createElement('span'),button=document.createElement('button');
 label.textContent=text;
 button.type='button';button.textContent='Undo';
 button.setAttribute('aria-label',ariaLabel);
 notice.append(label,button);
 notice.className='list-tag-notice';
 if(fixed) notice.classList.add('list-action-notice');
 undoItems.set(notice,{key,fixed});
 placeListNotices();
 const fade=notice.animate([{opacity:1},{opacity:1,offset:.5},{opacity:0}],{duration,fill:'forwards'});
 const remove=()=>{undoItems.delete(notice);notice.remove();};
 void fade.finished.then(()=>{remove();ended?.();},remove);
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
/** Give the request that reads the answers that the item shows. Without an unread answer, a card action reads nothing. */
function answerRequest(key,item){
 const fields=shownRequest(key,item);
 if(!fields) return null;
 const {replyChip,unreadAnswer}=(rowIn(content,key) ?? item).dataset;
 return replyChip==='answered' || unreadAnswer==='true' || fields.change_read ? fields : null;
}
/** Read the shown answers at the press of an action. The server reads them in the same request as the action. */
function startAnswerRead(data,key,signed){
 if(signed){
  const [keeper,id]=key.split('/');
  data.set('answer_read',String(new URLSearchParams({keeper,id,...signed})));
 }
 const answer=readAnswer(key);
 let finished=false;
 return {undo:answer.undo,repeat:answer.repeat,finish(result,saved){
  if(finished) return;
  finished=true;
  answer.end(saved || result?.answer_read===true,result);
 }};
}
/** Read the shown replies for a press that sends no action: the end of the Undo time of a tag removal, or a Tell that still sends. */
async function saveAnswerRead(key,fields,answer){
 // Without an unread update in the request, the item had no reply to read.
 const unread=signed=>/^[a-f0-9]{96}/.test(signed.request) || signed.change_read;
 if(!fields || !(fields instanceof Promise) && !unread(fields)){answer.end(true);return;}
 startListSave();
 let saved=false,outcome;
 try{
  const signed=await fields;
  if(unread(signed)){
   const [keeper,id]=key.split('/');
   const {response,result}=await postListAction(new URLSearchParams({action:'read-shown',words:'',until:'',keeper,id,
    request:freshListRequest(signed.request),token:signed.token,change_read:signed.change_read}),{buttonName:'Mark read'});
   if(!response.ok || result.applied===false) throw new Error(result.reason || 'HTTP '+response.status);
   outcome=result;
  }
  saved=true;
 }catch(error){
  console.error('The answer read failed: '+error.message);
  outcome={answer_unread:true};
 }finally{
  answer.end(saved,outcome);
  saving--;
  refreshAfterListSave(true);
 }
}
const rowHasFocus=key=>Boolean(rowIn(content,key)?.contains(document.activeElement));
/** Read the answer at the press of an edit. The focus goes to the next row when the row leaves. */
function readEditedAnswer(key,hadFocus=rowHasFocus(key)){
 const answer=readAnswer(key);
 const row=rowIn(content,key);
 if(hadFocus && row.hidden && listOwnsFocus()) focusAfterQuestion(row);
 return answer;
}
function queueTagSave(key,action,tag,{undo=false,query=''}={}){
 // A removal with an Undo reads the answer when the Undo time ends. The Undo itself reads nothing.
 const edit={action,words:tag,query,reads:!undo && !(action==='remove-tag' && Number(content.dataset.tagUndoSeconds)>0)};
 const draft=tagDrafts.get(key);
 const queue=tagSaves.get(key) ?? {edits:[]};
 tagSaves.set(key,queue);
 queue.edits.push(edit);
 queue.latest=edit;
 const addsTag=action==='add-tag' && !undo;
 if((addsTag || tagErrors.get(key)?.action!=='add-tag') && tagErrors.delete(key)) tableView.showHiddenActionResults();
 startListSave();
 const hadFocus=rowHasFocus(key);
 syncTagEditors(key);
 const answer=undo ? null : readEditedAnswer(key,hadFocus);
 return saveListTag(key,edit,draft,undo,answer).finally(()=>{
  queue.edits.splice(queue.edits.indexOf(edit),1);
  if(!queue.edits.length) tagSaves.delete(key);
  tagRequests.delete(key);
  syncTagEditors(key);
  saving--;
  refreshAfterListSave(true);
 });
}
function listItemName(key){
 return rowIn(content,key)?.querySelector('[data-label="Item"] strong')?.textContent.trim() || key;
}
async function readTagResult(response,receipt=false){
 const result=await response.json();
 if(result.applied===false) return result;
 if(response.status===202 && result.reason) return {held:result.reason};
 if(!response.ok) throw new Error(result.reason || 'HTTP '+response.status);
 if(receipt && result.state==='saved' && result.tags===undefined) return result;
 if(!Array.isArray(result.tags) || !result.tags.every(tag=>typeof tag==='string'))
  throw new Error('The response has no saved tags.');
 return result;
}
function clearSavedNotice(key,action){
 tableView.clearSavedPressNotice(key,action);
 const card=activeListCard();
 if(card?.item?.dataset.key===key) card.view.clearSavedPressNotice(action);
}
async function saveListTag(key,edit,draft,undo,answer){
 const [keeper,id]=key.split('/');
 const {action,words,query,reads}=edit;
 const fields=tagRequest(key,keeper,id);
 let request='',result,reply,saved=false,message;
 // The read after a removal belongs to the replies at the press.
 const endRead=done=>{if(done && !reads) void saveAnswerRead(key,fields,answer);else answer.end(done,reply);};
 try{
  const signed=fields instanceof Promise ? await fields : fields;
  const {token}=signed;
  request=freshListRequest(signed.request);
  const body=new URLSearchParams({action,words,until:'',keeper,id,request,token});
  if(reads) body.set('change_read',signed.change_read);
  result=await readTagResult(await heldFetch(location.pathname,{method:'POST',body,allowUndo:false,
   slot:'tags/'+key,itemName:listItemName(key),buttonName:action,requestTimeoutSeconds:listRequestSeconds()}),true);
  reply=result;
  if(result.applied===false){answer?.end(false);return false;}
  if(result.held){
   if(tagSaves.get(key).latest===edit) tagErrors.set(key,{message:result.held});
   if(answer) endRead(true);
   return true;
  }
  saved=true;
  clearSavedNotice(key,action);
 }catch(error){
  message=error.message;
 }
 if(request && !result?.tags){
  const query=new URLSearchParams({'item-state':id,keeper});
  if(action==='remove-tag'){
   query.set('tag-removal-request',request);
   query.set('tag-removal',words);
  }
  try{
   result=await readTagResult(await fetch(location.pathname+'?'+query,{cache:'no-store',signal:listRequestSignal()}));
  }catch{
   if(!saved) message+=' The current tags could not be read.';
  }
 }
 if(!saved){
  if(tagSaves.get(key).latest===edit) tagErrors.set(key,{action,message});
  if(query && tagDrafts.get(key)===draft && !result?.tags.includes(normalizeListTag(words)))
   tagDrafts.set(key,{text:query});
 }
 const tags=result?.tags;
 if(saved && action==='add-tag' && !undo && tagDrafts.get(key)===draft) tagDrafts.delete(key);
 const queue=tagSaves.get(key);
 if(tags && (saved || queue.edits.includes(queue.latest))) tableView.preserveRecordRowTop(()=>{
  for(const row of tagRows(key)) updateListTags(row,tags);
  tableView.apply();
 });
 const removed=action==='remove-tag' ? result?.removed_tags ?? [] : [];
 for(const tag of removed) offerListUndo({key,text:'Removed "'+tag+'".',ariaLabel:'Undo removal of '+tag,
  restore:async()=>{
   answer.undo();
   const restored=await queueTagSave(key,'add-tag',tag,{undo:true});
   if(!restored) answer.repeat();
   return restored;
  },
  failure:'Could not restore "'+tag+'".',ended:()=>{if(!reads) endRead(true);}});
 if(answer && (reads || !removed.length)) endRead(saved);
 return saved || Boolean(undo && tags?.includes(words));
}
"""



class WorkPreview(str):
    """Include this script section only on the new page. Keep the old page bytes unchanged."""


def list_script_parts(definition: workflow.Definition) -> tuple[str, ...]:
    # Keep the search keys and the saved values in the browser. Translate only the text of a pill.
    labels = {member.value: definition.word(member)
              for member in (*list_records.ItemState, *list_records.ItemMark, list_records.ItemType.QUESTION)
              if definition.word(member) != member.value}

    def pill_text(expression: str) -> str:
        if not labels:
            return expression
        words = json.dumps(labels).replace("<", r"\u003c")
        return f"{words}[{expression}] ?? {expression}"

    search = search_labels(definition)

    def quoted_text(member: workflow.Member) -> str:
        return json.dumps(definition.word(member))[1:-1].replace("'", r"\u0027").replace("<", r"\u003c")

    working_label = quoted_text(list_records.ItemState.WORKING)
    # Type labels in the HTML also need a new script version when an open tab refreshes.
    types = {kind.name: definition.word(kind) for kind in list_records.ItemType if definition.word(kind) != kind.value}
    stamp = ""
    if types:
        stamp = "/* types " + hashlib.sha256(json.dumps(types).encode()).hexdigest()[:16] + " */"
    return (stamp + page_frame.REFRESH_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT + page_frame.MOTION_SCRIPT + record_table.SCRIPT
          + page_frame.LIST_ROW_TOGGLE_SCRIPT + page_frame.COUNTED_FOLD_SCRIPT
          + fuzzy_search.HIGHLIGHT_SCRIPT
          + review_legacy.SHOW_ALIAS_SCRIPT
          + review_page.REVIEW_FORM_SCRIPT
          + record_table.DATE_TIME_SCRIPT + '''(() => {
''' + save_outbox.TYPED_WORDS + waiting_presses.script((PAGE_PATH, studio_page.PAGE_PATH)) + for_you_page.STOPS_SCRIPT + TAG_SCRIPT + '''
const newAnswerMarkup=''' + json.dumps(new_answer_html(definition)) + ''';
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
    for state in list_records.ItemState
}) + r''';
const showAliases=''' + json.dumps(SHOW_ALIASES) + r''';
const filterFacets=''' + json.dumps(FILTER_FACETS) + r''';
const staffFilters=''' + json.dumps(STAFF_FILTERS) + r''';
const linkRevealFields=''' + json.dumps(LINK_REVEAL_FIELDS) + r''';
const parkedSearchLabel=''' + json.dumps(PARKED_SEARCH_LABEL) + r''';
const stateSearchText=''' + json.dumps(search.states).replace("<", r"\u003c") + r''';
const markSearchText=''' + json.dumps(search.marks).replace("<", r"\u003c") + r''';
const [foldRanges,searchCaseFold]=''' + json.dumps(
    (search_fold.RANGES, search_fold.EXCEPTIONS), ensure_ascii=False, separators=(",", ":")) + r''';
for(const [start,end,step,offset] of foldRanges)
 for(let point=start;point<=end;point+=step) searchCaseFold[point]=String.fromCodePoint(point+offset);
const foldSearchCharacter=character=>searchCaseFold[character.codePointAt(0)] ?? character;
const normalizeWords=words=>words.trim().replace(/\r\n?/g,'\n').replace(/\0/g,'\ufffd')
 .replace(/[A-Z\u0080-\u{10ffff}]/gu,foldSearchCharacter);
const repairWordWhitespace=''' + json.dumps(the_list.REPORT_WORD_WHITESPACE) + r''';
function normalizeRepairWords(words){
 let start=0,end=words.length;
 while(start<end && repairWordWhitespace.includes(words[start])) start++;
 while(end>start && repairWordWhitespace.includes(words[end-1])) end--;
 return words.slice(start,end);
}
const searchFields=Object.entries(''' + json.dumps(SEARCH_FIELDS) + r''').map(([field,pattern])=>
 [field,pattern && new RegExp(pattern)]);
const searchNumberPrefix=new RegExp(''' + json.dumps(SEARCH_NUMBER_PREFIX) + r''');
const deliveryParking=''' + json.dumps(list_records.ParkUntilDelivered.DELIVERED) + r''';
const questionFromNate=''' + json.dumps(list_records.QuestionItemKind.FROM_NATE) + r''';
const markReadCloses=''' + json.dumps(MARK_READ_CLOSES_QUESTION) + r''';
const closedItemNotes=''' + json.dumps(CLOSED_ITEM_TEXT) + r''';
const closedItemText=closedItemNotes.closed;
function showClosedNotes(item){
 const key=item.dataset.key;
 const pending=[...pendingChangeVerdicts.values()].some(action=>
  action.itemKey===key && action.outcome==='question' && !action.undone);
 for(const copy of new Set([item,...studioCopies(key)])){
  const first=recordDetails(copy)?.querySelector('[data-closed-note]')?.firstChild;
  if(!first?.nodeValue) continue;
  const prior=Object.values(closedItemNotes).find(text=>first.nodeValue.startsWith(text));
  const text=pending ? closedItemNotes.answering : closedItemNotes[copy.dataset.replyChip] ?? closedItemText;
  if(prior && prior!==text) first.nodeValue=text+first.nodeValue.slice(prior.length);
 }
}
const isParked=data=>data.parked==='true' || data.parked===deliveryParking;
const itemMarks=data=>JSON.parse(data.marks || '[]');
const chipByMark=''' + json.dumps(CHIP_BY_MARK) + r''';
const markTones=''' + json.dumps(MARK_TONES) + r''';
const primaryMarkByState=''' + json.dumps(PRIMARY_MARK_BY_STATE) + r''';
const statePillHidingMarks=''' + json.dumps(STATE_PILL_HIDING_MARKS) + r''';
function primaryMark(state,marks){
 const mark=primaryMarkByState[state];
 return marks.includes(mark) ? mark : undefined;
}
const questionNeedsRead=data=>data.questionItem!==undefined &&
 (data.state==='Answered' || data.unreadAnswer==='true');
let stopQuestions=new Set();
/** Find a press when the presses that wait answer each question of this row. */
function savedRow(data){
 if(data.needsMe!=='true' || data.waitAsks===undefined || !waitingRows.any() ||
    isParked(data) && data.askedAfterPark!=='true') return;
 const asks=JSON.parse(data.waitAsks).map(ask=>waitingRows.find(data.key,ask));
 return asks.every(Boolean) ? asks[0] : undefined;
}
// Each action reads the answer of its row at the press. The list from after the save shows the result.
const answerReads=new Set();
// An action on an item with unsaved words does not take it out of Answered.
const answerIsRead=key=>[...answerReads].some(read=>read.key===key) && !waitingRows.unsavedItems().has(key);
function readAnswer(key){
 const read={key,saved:false};
 const redraw=()=>{if(selectedShowIs('answered')) tableView.applyAction();};
 const repeat=()=>{answerReads.add(read);redraw();};
 const undo=()=>{if(answerReads.delete(read)) redraw();};
 repeat();
 // The action removed the reasons above the rows.
 queueMicrotask(()=>keepAnswerReadReason(key));
 /** The reply of the action tells if the server read the answers. */
 return {repeat,undo,end(saved,result){
  const failed=Boolean(result?.answer_unread);
  if(saved && !failed) read.saved=true;else undo();
  if(failed || saved && result?.answer_read!==false) showAnswerRead(key,failed);
 }};
}
const answerReadNotice={questionKey:'answer-read',message:'The answer is still unread.'};
/** Show the reason of a failed read above the rows until a read succeeds. No text of an action replaces it. */
function showAnswerRead(key,failed,kind='failure'){
 const row=rowIn(content,key);
 if(!row) return;
 const {questionKey,message}=answerReadNotice,label='Item '+row.dataset.number;
 if(failed) tableView.showActionResult(row,undefined,label,{kind,message,questionKey,hiddenMessage:label+': '+message});
 else tableView.clearActionNotice(row,questionKey,text=>text===message);
}
/** A new action does not end the reason of an earlier failed read. The row does not come back for it. */
function keepAnswerReadReason(key){
 const row=rowIn(content,key);
 if(row && tableView.actionNotice(row,answerReadNotice.questionKey)) showAnswerRead(key,true,'success');
}
function releaseSavedAnswerReads(){
 for(const read of answerReads) if(read.saved) answerReads.delete(read);
}
function listRowChip(data){
 const replyChip=data.replyChip==='answered' && answerIsRead(data.key) ? undefined : data.replyChip;
 if(data.state==='Closed') return replyChip==='answered' || replyChip==='answering' ? replyChip : 'closed';
 if(replyChip && replyChip!=='needs-me') return replyChip;
 const parked=isParked(data) && data.askedAfterPark!=='true';
 if(parked) return 'parked';
 if(data.needsMe==='true' && !savedRow(data)) return 'needs-me';
 return itemMarks(data).map(mark=>chipByMark[mark]).find(value=>value && value!=='needs-me') ?? chipByState[data.state];
}
// Keep the row in place, but count it under its current state.
function listFilterMatch(data,chips,show){
 if(chips.length && data.keptShow===show) return data.keptMatch;
 // Needs me keeps a saved row below the rows that wait, but no chip counts it.
 if(show==='needs-me' && chips.length && !stopQuestions.has(data.key) && savedRow(data)) return show;
 return chips.includes(show) ? show : chips[0];
}
function keepInShow(item){
 const show=closedRowsSelection?.active.show;
 // An action reads the answer, so it takes the row out of Answered.
 if(!show || selectedShowIs('all','answered')) return;
 item.dataset.keptShow=show;
 item.dataset.keptMatch=item.closest('[data-linked-item]') ? listRowChip(item.dataset) : show;
}
function releaseFromShow(item){
 delete item.dataset.keptShow;
 delete item.dataset.keptMatch;
}
const selectedShowIs=(...shows)=>shows.includes(closedRowsSelection?.active.show);
// Words for a request in Needs me leave the List. Other words keep the item in its place.
// All shows each item, so all words keep the item there.
const sendKeepsRow=item=>selectedShowIs('all') || !['needs-me','question'].includes(listRowChip(item.dataset));
// An open question keeps the item only where the question is the reason for its place.
const workQuestionKeepsRow=item=>item.dataset.workQuestion==='true' && selectedShowIs('all','question');
const studioQuestionKeepsRow=(item,answered)=>selectedShowIs('all','question','needs-me') &&
 [...recordDetails(item).querySelectorAll('[data-studio-question-card]:not([data-send-pending])')].some(card=>card!==answered);
function listFilterChips(data){
 if(data.undoPending==='true' || data.sendHeld!==undefined) return [];
 const chip=listRowChip(data);
 // The read of the reply does not answer an open question.
 const answered=chip==='answered' || data.replyChip==='answered' && answerIsRead(data.key);
 const chips=data.lateReason && data.state==='Working' ? [chip,'late'] : [chip];
 if(data.state==='Closed') return chips;
 if(!data.conversationChip){
  const parked=isParked(data) && data.askedAfterPark!=='true';
  if(data.agentQuestion==='true'){
   if(chip==='needs-me' && data.openAsk==='true') chips.push('question');
   else if(answered && (data.openAsk==='true' || !parked)
   || chip==='parked' && data.replyChip==='needs-me' && data.openAsk==='true') chips[0]='question';
  }
  if(data.openFollowup==='true' && !parked && chip!=='answering') chips.push('answering');
 }
 if(data.workQuestion==='true' && !chips.includes('question')) chips.push('question');
 if(data.needsMe==='true' && chip!=='parked' && !savedRow(data)){
  // A refusal has its own question row. A Go on the same item is a separate decision.
  if(stopQuestions.has(data.key)) return chips.filter(value=>value!=='needs-me');
  if(!chips.includes('needs-me')) chips.push('needs-me');
 }
 return chips;
}
const newAnswerMark=''' + json.dumps(list_records.ItemMark.NEW_ANSWER) + r''';
const showsNewAnswer=data=>listRowChip(data)==='answered' ||
 Boolean(data.hasConversation || data.conversationChip) && data.unreadAnswer==='true';
// Give the reply pill and the marks that a row shows. The row and the search use them.
function rowMarks(data){
 const saved=itemMarks(data),hiddenState=statePillHidingMarks.find(mark=>saved.includes(mark));
 const reply=hiddenState ? undefined : replyPills[data.replyPill];
 const marks=reply ? [] : saved.filter(mark=>mark!==newAnswerMark);
 if(showsNewAnswer(data)) marks.push(newAnswerMark);
 return {reply,hiddenState,marks};
}
const questionType=''' + json.dumps(type_value(list_records.ItemType.QUESTION)) + r''';
const replyPills=''' + json.dumps({chip.value: [chip.label, tone] for chip, tone in QUESTION_PILLS.items()}) + r''';
const questionChips=new Set(''' + json.dumps([chip.value for chip in QUESTION_CHIPS]) + r''');
const questionTypeChips=new Set(''' + json.dumps([chip.value for chip in QUESTION_TYPE_CHIPS]) + r''');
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
 return type===questionType ? !questionTypeChips.has(value) &&
  !(['needs-me','delivered','late'].includes(value) && Number(button.dataset.filterCount)>0)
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
// Keep the server order before filters sort the rows. Never keep a second tree.
function studioRows(list,etag){
 const table=etag && location.pathname===studioPath && studioTable(list);
 return table ? new Map(Array.from(table.tBodies,row=>[row.dataset.key,Number(row.dataset.order)])) : null;
}
function studioVersion(etag,facts,rows){return etag ? {etag,facts,rows,saveVersion:listSaveVersion} : null;}
const initialTag=studioStatus.dataset.studioEtag;
if(initialTag) shownVersion=studioVersion(initialTag,pageRefreshFacts(),studioRows(content,initialTag));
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
heldFetch.itemPress=waitingPress;
const waitingRows=createWaitingPresses({resolve:key=>resolveListKey(content,key),changed:ended=>{
 // The save holds again before its row can leave, so the table keeps the details of that row open.
 for(const [id,send] of unsavedSends) if(!waitingRows.isFailed(id)) holdRefresh(send,true);
 for(const [id,{item,show,showsOthers}] of unsavedSends){
  const isUnsaved=waitingRows.showsUnsaved(id,showsOthers ? item : undefined);
  if(isUnsaved!==undefined) show(isUnsaved);
 }
 tableView.apply(false);
 markSavedAnswers();
 for(const [id,send] of unsavedSends) if(waitingRows.isFailed(id)) holdRefresh(send,false);
 if(ended){
  returnRefusals();
  void pageRefresh.refresh(true);
 }
}});
// The page of a send brings its item back while the server has not saved the press.
const unsavedSends=new Map();
/**
 * Call `show` when this send on `item` is not saved, and again when it is. With `showsOthers`, a different press on the item counts too.
 * The caller starts the List save before the send, and ends it after the send. `send` calls its second argument if the caller ends it before that.
 */
function followSend(item,send,show,showsOthers=false){
 const press={item,show,showsOthers,holdsRefresh:true};
 let sendId;
 return send(id=>{sendId=id;unsavedSends.set(id,press);},()=>{
  if(!press.holdsRefresh){holdRefresh(press,true);refreshAfterListSave(true);}
  press.saveEnded=true;
 }).finally(()=>{
  holdRefresh(press,true);
  unsavedSends.delete(sendId);
 });
}
function followHold(item,hold,show,showsOthers){
 const post=hold.post;
 // The form ends its List save when the server has the press and only the delivery waits.
 const endsSave=(onPending,endSave)=>onPending && (async reply=>{
  const isSaved=await onPending(reply);
  if(isSaved) endSave();
  return isSaved;
 });
 hold.post=(url,options,...args)=>followSend(item,(follow,endSave)=>post(url,{...options,onRequestId(id){
  follow(id);
  options.onRequestId?.(id);
 },onPending:endsSave(options.onPending,endSave)},...args),show,showsOthers);
 // Continue a send of an earlier page.
 hold.resume=(id,options)=>followSend(item,(follow,endSave)=>{
  follow(id);
  return heldFetch.resume(id,{...options,onPending:endsSave(options.onPending,endSave)});
 },show,showsOthers);
}
/** A failed save can take minutes, so it does not stop the refresh of the other rows. Its own row waits for its result. */
function holdRefresh(send,holds){
 if(send.saveEnded || send.holdsRefresh===holds) return;
 send.holdsRefresh=holds;
 if(holds){
  startListSave();
  refreshNeeded=true;
 }else{
  saving--;
  refreshAfterListSave(true);
 }
}
/** The items with a press of this page that is not saved. */
function unsavedItems(){
 return new Set([...unsavedSends.values()].filter(send=>!send.holdsRefresh).map(send=>resolveListKey(content,send.item)));
}
waitingRows.read(content.dataset.waitingPresses,-Infinity);
/** Show the text in place of the buttons in the open item. */
function markSavedAnswers(items=[tableView.openItem,activeListCard()?.item]){
 for(const item of items){
  const detail=item && recordDetails(item);
  if(!detail) continue;
  const {key}=item.dataset,shown=[];
  const find=answer=>{
   const press=waitingRows.any() ? waitingRows.find(key,answer) : undefined;
   if(press) shown.push(press);
   return press;
  };
  for(const box of detail.querySelectorAll('.list-ask[data-ask]')) showSavedAnswer(box,find(box.dataset.ask));
  for(const form of detail.querySelectorAll('.list-ask:not([data-ask]) form[data-agent-reply]'))
   showSavedAnswer(form.closest('.list-ask'),find(form.dataset.agentReply));
  for(const card of detail.querySelectorAll('[data-studio-question-card]')) showSavedAnswer(card,find(card.dataset.studioQuestionCard));
  const marked=detail.querySelector('.list-ask[data-saved-answer],[data-studio-question-card][data-saved-answer]');
  // Nate can still write in the item, so its composer stays. It names each unsaved press that has no box.
  const unsaved=waitingRows.unsaved(key,shown);
  const full=unsaved ?? (marked ? undefined : find('')),forms=detail.querySelectorAll('[data-feedback-form]');
  for(const form of forms){
   showSavedAnswer(form,full,line=>form.before(line));
   form.showUnsavedPresses?.(waitingRows.unsaved(key));
  }
  // An item with no composer shows the text at its status line.
  const status=!forms.length && actionNoticeStatus(item);
  if(status) showSavedAnswer(status,full,line=>status.before(line));
  if(item===tableView.openItem) tableView.showHiddenActionResults();
 }
}
/** Give the reason and the full message for the line above the rows. */
function* unsavedReasons(){
 const notice=(key,reason,text=reason)=>({key,reason,hiddenMessage:'Item '+key.split('/L').at(-1)+': '+text});
 for(const [key,{message,hiddenMessage}] of tagErrors) if(hiddenMessage) yield {key,reason:message,hiddenMessage};
 for(const key of waitingRows.unsavedItems()){
  const press=waitingRows.unsaved(key);
  if(!press.ids.every(id=>stops.showsPress?.(id))) yield notice(key,savedAnswerText(press));
 }
 for(const [key,draft] of drafts) if(draft.error) yield notice(key,draft.error);
 for(const edits of [failedTitles,failedDescriptions]) for(const [key,edit] of edits)
  yield notice(key,edit.message,edit.message+' You wrote: “'+edit.draft+'”');
}

// Each pending row has a position in the sorted table and the same filter data as its rendered row.
const studioRowsURL=location.pathname+location.search;
const pendingStudioRows=new Map();
let studioQueue=[];
function readStudioIndex(){
 const index=content.querySelector('[data-studio-index]');
 if(!index) return;
 const [count,columns,sort]=JSON.parse(index.textContent);
 index.remove();
 const fields=Object.entries(columns);
 for(let position=0;position<count;position++){
  const value=column=>column[column.length===1 ? 0 : position];
  const dataset={};
  for(const [name,column] of fields){
   const field=value(column);
   if(field!==null) dataset[name]=field;
  }
  dataset.key??=dataset.keeper+'/L'+dataset.number;
  dataset.sortValues=sort.map(value);
  shownVersion?.rows?.set(dataset.key,Number(dataset.order));
  dataset.key=decodeURIComponent(dataset.key);
  pendingStudioRows.set(dataset.key,{dataset,position,anchor:document.createComment('')});
 }
}
readStudioIndex();
function orderStudioRows(rows){
 const table=studioTable(content);
 let previous=table.tHead;
 for(const item of rows){
  const node=item.anchor ?? item;
  if(previous.nextSibling!==node) previous.after(node);
  previous=node;
 }
 studioQueue=rows;
}
function studioItems(){
 if(!pendingStudioRows.size) return [...content.querySelectorAll('[data-list-item]')];
 const rows=studioQueue.map(item=>item.loaded ?? item);
 return rows.concat([...content.querySelectorAll('[data-linked-item] [data-list-item]')]);
}
let studioPointerHold=null;
function clearStudioPointerHold(hold){
 if(!hold || studioPointerHold!==hold) return;
 studioPointerHold=null;
 clearTimeout(hold.timer);
 hold.resolve();
}
// Hold the button briefly when the mouse enters it.
document.addEventListener('pointerover',event=>{
 if(!event.isPrimary || event.pointerType!=='mouse' || event.buttons || studioPointerHold) return;
 const button=event.target instanceof Element &&
  event.target.closest('[data-list-item] [data-feedback-form] button:is([value="question"],[value="read"])');
 const duration=Number(content.dataset.actionHoverHoldMs);
 if(!button || !duration || button.contains(event.relatedTarget)) return;
 const hold={id:event.pointerId,button,...Promise.withResolvers()};
 hold.timer=setTimeout(()=>clearStudioPointerHold(hold),duration);
 studioPointerHold=hold;
},true);
document.addEventListener('pointerout',event=>{
 const hold=studioPointerHold;
 if(hold?.id===event.pointerId && hold.button && !hold.button.contains(event.relatedTarget)) clearStudioPointerHold(hold);
},true);
document.addEventListener('pointerdown',event=>{
 if(!event.isPrimary || event.button!==0) return;
 clearStudioPointerHold(studioPointerHold);
 if(event.target instanceof Element && event.target.closest('[data-list-item], [data-list] [data-filter-row] button[data-filter-value]'))
  studioPointerHold={id:event.pointerId,...Promise.withResolvers()};
},true);
function finishStudioPointerHold(event){
 const hold=studioPointerHold;
 if(hold?.id!==event.pointerId) return;
 // Let the browser dispatch the click before any redraw moves the pressed control.
 setTimeout(()=>clearStudioPointerHold(hold),0);
}
for(const event of ['pointerup','pointercancel']) document.addEventListener(event,finishStudioPointerHold,true);
document.documentElement.addEventListener('pointerleave',finishStudioPointerHold);
window.addEventListener('blur',()=>clearStudioPointerHold(studioPointerHold));
document.addEventListener('visibilitychange',()=>{
 if(document.hidden) clearStudioPointerHold(studioPointerHold);
});
async function waitForStudioPointerHold(){
 // The List reads more after the pause of a refresh, so its last wait before each new card also waits for the feedback pane.
 while(studioPointerHold || document.feedbackPane) await (studioPointerHold ?? document.feedbackPane).promise;
}

const actionPath=content.dataset.listPath || location.pathname;
const goPath=''' + json.dumps(go_ledger.GO_PATH) + r''',goWordsPath=''' + json.dumps(go_ledger.GO_WORDS_PATH) + r''';
const closedFilterRows=list=>JSON.parse(list.dataset.closedRows || '[]');
function knownClosedRows(list){
 const keys=new Set(closedFilterRows(list).map(row=>row.key));
 for(const row of list.querySelectorAll('[data-list-item][data-state="Closed"]')) keys.add(row.dataset.key);
 return keys;
}
const hasClosedRow=(list,key)=>knownClosedRows(list).has(resolveListKey(list,key));
// The switch keeps rows with a pending question or an unread answer visible.
const closedShown=()=>content.dataset.showClosed!=='false';
const closedHidden=data=>!closedShown() && listRowChip(data)==='closed' &&
 data.key!==tableView.linkedItem && !tableView.opened.has(data.key) && !itemHasWords(data.key);
let closedKeys=knownClosedRows(content);
// Until the Closed rows load, the filters count them from their filter values.
let closedPending=pendingClosedRows(content),closedRowsRead=null,closedRowsVersion='',closedRowsFailed=false;
let closedRowsRetry=null;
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
  return await readStudioDetail(list.dataset.closedRowsUrl);
 }catch(_){}
 return undefined;
}
const missingRows=new Map();
async function resolveMissingRow(key){
 let row;
 try{
  const query=new URLSearchParams({item:key,detail:'1'});
  const template=document.createElement('template');
  template.innerHTML=await readUntilLoaded(()=>readStudioDetail(actionPath+'?'+query),()=>true);
  row=template.content.querySelector('[data-linked-row]')?.content.querySelector('[data-list-item]');
  if(row){
   row.dataset.key=decodeURIComponent(row.dataset.key);
   if(row.dataset.key!==key) throw new Error('Wrong item');
   recordDetails(row).innerHTML=template.content.querySelector('[data-list-card-detail]').innerHTML;
  }
 }catch(_){row=null;}
 await waitForStudioPointerHold();
 const linked=tableView.linkedItem===key,old=rowIn(content,key);
 if((!linked && !new Set(draftKeys()).has(key)) || (old && (!row || !needsClosedRow(old))) || pendingStudioRows.has(key)){
  missingRows.delete(key);return;
 }
 if(!row){
  missingRows.set(key,'Item #'+key.split('/L').pop()+' is not on the List');
  tableView.apply(false);
  return;
 }
 missingRows.delete(key);
 closedKeys.add(key);
 row.dataset.closedRow='exact';
 const restoreFocus=closedRowFocus();
 if(old) old.replaceWith(row);
 else content.querySelector('.list-table table').append(row);
 closedPending=pendingClosedRows(content);
 if(rowHasWords(row)) retainedRows.add(key);
 if(linked) tableView.followItemLink({inheritFilters:true});
 else{
  tableView.apply(false);
  restoreFocus();
 }
}
// A new copy of a Closed row, or its new status, takes the focus of the part that it replaces.
function closedRowFocus(){
 const field=listOwnsFocus() && content.contains(document.activeElement) ? document.activeElement : null;
 const key=recordFromDetail(field)?.dataset.key;
 const link=key && field.matches('[data-list-review-card],[data-list-linked-card]') ? reviewLinkPlace(field) : null;
 return ()=>{
  if(!key || field.isConnected) return;
  if(link) return restoreReviewLink(link);
  const row=rowIn(content,key);
  const control=row && !row.hidden && (field.id && document.getElementById(field.id) || row.querySelector('.list-toggle'));
  (control || content.querySelector('#list-search')).focus({preventScroll:true});
 };
}
function loadClosedRows(){
 const readFrom=content,version=readFrom.dataset.closedVersion;
 if(!readFrom.dataset.closedRowsUrl || closedRowsRead || closedRowsRetry || version===closedRowsVersion) return closedRowsRead;
 // A List with no Closed items has no rows to read.
 if(!closedKeys.size){
  closedRowsFailed=false;closedRowsVersion=version;
  return null;
 }
 closedRowsRead=(async()=>{
  const markup=await readClosedRows(readFrom);
  // Add the rows after the first contentful paint, so that paint never waits for them.
  await firstContentfulPaint();
  await waitForStudioPointerHold();
  // A refresh can replace the list without changing the Closed rows.
  const list=content;
  if(version!==list.dataset.closedVersion) return;
  closedRowsFailed=markup===undefined;
  if(closedRowsFailed){
   // A link to a closed item now shows its notice; the next refresh reads the rows again.
   // Only that link needs the redraw, which stops each row motion.
   if(closedKeys.has(tableView.linkedItem)) tableView.preserveRecordRowTop(()=>tableView.apply(false));
   return;
  }
  const rows=document.createElement('template');
  rows.innerHTML='<table>'+markup+'</table>';
  const table=list.querySelector('.list-table table');
  const linked=tableView.linkedItem;
  // A link clicked before this read names a row that arrives now; the page goes to it.
  const linkedArrives=Boolean(linked && closedKeys.has(linked) && !rowIn(list,linked));
  const restoreFocus=closedRowFocus();
  for(const row of rows.content.querySelectorAll('[data-list-item]')){
   if(row.dataset.key.includes('%')) row.dataset.key=decodeURIComponent(row.dataset.key);
   if(!closedKeys.has(row.dataset.key)) continue;
   const existing=rowIn(list,row.dataset.key);
   row.dataset.closedRow='';
   // The open row keeps its card; the server rows of linked items are already current.
   if(!existing) table.append(row);
   else if(existing.hasAttribute('data-closed-row') && existing!==tableView.openItem && !rowHasWords(existing)) existing.replaceWith(row);
  }
  closedPending=pendingClosedRows(list);closedRowsLoaded=true;
  for(const row of table.querySelectorAll('[data-closed-row]')) void followRunningSend(row);
  if(closedPending.length || rows.content.querySelector('[data-closed-rows-pending]')){
   closedRowsRetry=setTimeout(()=>{
    closedRowsRetry=null;
    loadClosedRowsWhenShown();
   },1000);
  }else closedRowsVersion=version;
  // A link that named a closed item before its row loaded opens the item now.
  if(linkedArrives || linked && closedKeys.has(linked) && !tableView.opened.has(linked))
   tableView.followItemLink({inheritFilters:true});
  else{
   tableView.preserveRecordRowTop(()=>tableView.apply(false));
   showClosedReviews(shownClosedReviewRows());
   restoreFocus();
  }
 })().finally(()=>{
  closedRowsRead=null;
  if(version!==content.dataset.closedVersion) loadClosedRowsWhenShown();
 });
 return closedRowsRead;
}
// A Closed row can show under the Closed chip, for a search or a link, when no open row matches,
// or under All when the reader reaches the end of the open rows.
function closedRowsShown(){
 if(!closedRowsSelection) return false;
 const {active,matches,count}=closedRowsSelection;
 // A direct lookup already supplied its row and detail.
 const needsRows=key=>closedKeys.has(key) && !retainedRows.has(key) && rowIn(content,key)?.dataset.closedRow!=='exact';
 if(needsRows(tableView.linkedItem) || [...active.keys].some(needsRows)) return true;
 if(!closedShown() || !closedPending.some(entry=>matches(entry,active))) return false;
 return active.show==='closed' || Boolean(active.query) || count===0 || closedRowsEndSeen;
}
// Rows that the page read once stay current on each new version.
// A row that closed on this page stays in place until the read replaces it.
function loadClosedRowsWhenShown(){
 if(closedRowsLoaded || content.querySelector('[data-closed-row=""]') || closedRowsShown()) void loadClosedRows();
 loadClosedReviews();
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
 const closed=knownClosedRows(fresh);
 const present=new Set(Array.from(fresh.querySelectorAll('[data-list-item]'),row=>row.dataset.key));
 for(const row of content.querySelectorAll('[data-list-item]')){
  if(!closed.has(row.dataset.key) || rowHasWords(row) || present.has(resolveListKey(fresh,row.dataset.key))) continue;
  row.dataset.closedRow='';
  table.append(row);
  present.add(row.dataset.key);
 }
}
async function loadStudioRows(savedTop){
 if(!Number.isFinite(savedTop)) return readStudioBatches();
 const cancel=()=>{savedTop=undefined;};
 cancelRecordRestore=cancel;
 bindRecordScroll();
 try{
  const place=location.hash,list=content;
  await readStudioBatches();
  if(list===content && Number.isFinite(savedTop) && location.hash===place) scrollTo({top:savedTop,behavior:'instant'});
 }finally{
  if(cancelRecordRestore===cancel) cancelRecordRestore=undefined;
  bindRecordScroll();
 }
}
async function readStudioBatches(){
 const list=content;
 await firstContentfulPaint();
 const height=studioTable(list).querySelector('.list-row')?.getBoundingClientRect().height || desktopRowHeight;
 const size=Math.max(1,Math.ceil(innerHeight/height));
 while(list===content && pendingStudioRows.size){
  const priority=[tableView.linkedItem,...tableView.opened,pendingQuestionFocus?.key,activeDialogCard?.waitsFor];
  const batch=new Set(priority.map(key=>pendingStudioRows.get(key)).filter(Boolean));
  for(const item of studioQueue){
   if(!item.hidden && pendingStudioRows.has(item.dataset.key)) batch.add(item);
   if(batch.size>=maxWindowRows) break;
  }
  for(const item of pendingStudioRows.values()){
   if(batch.size>=maxWindowRows) break;
   batch.add(item);
  }
  const headers={'X-Studio-Rows':Array.from(batch,item=>item.position).join(','),'If-Match':initialTag};
  const response=await fetch(studioRowsURL,{headers,cache:'no-store',signal:listRequestSignal()});
  if(!response.ok || response.headers.get('ETag')!==initialTag) throw new Error('Studio rows changed.');
  const table=document.createElement('table');
  table.innerHTML=await response.text();
  const rows=[...table.tBodies];
  if(rows.length!==batch.size) throw new Error('Studio rows are missing.');
  while(rows.length){
   await waitForStudioPointerHold();
   if(list!==content) return;
   let linked=false,opened=false;
   tableView.preserveRecordRowTop(()=>{
    for(const row of rows.splice(0,size)){
     const key=decodeURIComponent(row.dataset.key),item=pendingStudioRows.get(key);
     if(!batch.delete(item)) throw new Error('Studio row changed.');
     row.dataset.key=key;
     row.hidden=item.hidden;
     item.anchor.replaceWith(row);
     item.loaded=row;
     if(answerNotices.has(key)) placeAnswerNotice(key);
     pendingStudioRows.delete(key);
     void followRunningSend(row);
     if(key===tableView.linkedItem) linked=true;
     if(tableView.opened.has(key)) opened=true;
    }
   });
   if(listSearchQuery) updateSearchWindow();
   if(linked) tableView.followItemLink({inheritFilters:true,revealInView:true});
   else if(opened) tableView.apply(false);
   resumeQuestionFocus();
   const picker=document.activeElement;
   if(picker?.matches('[data-link-add-input][aria-expanded="true"]')) showLinkMatches(picker,true);
   if(rows.length) await new Promise(resolve=>setTimeout(resolve,0));
  }
 }
 studioQueue=[];
 if(list===content){
  void loadListCounts();
  watchClosedRowsEnd();
  loadClosedRowsWhenShown();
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
function setClosedFormButtons(form,controls=form){
 delete form.dataset.sending;
 // A Closed answered question keeps its work item menu (List 1677).
 controls.querySelectorAll('button').forEach(button=>button.disabled=!button.closest('[data-work-item-menu]'));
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
 const step=item.querySelector('[data-label="Next step"]').cloneNode(true);
 // A number in the band goes to its item. It opens no dialog.
 for(const number of step.querySelectorAll('[data-list-linked-card]')){
  number.removeAttribute('data-list-linked-card');
  number.removeAttribute('aria-haspopup');
 }
 band.querySelector('.list-top-next').append(...step.childNodes);
 const eta=band.querySelector('small');
 for(const pill of item.querySelectorAll('.list-row [data-label="State"] > .list-state'))
  eta.before(pill.cloneNode(true));
 eta.textContent='ETA '+item.querySelector('.list-eta-text').textContent;
 return band;
}
function priorityRows(producer,numbers){
 const rows=new Set();
 for(const candidate of new Set(numbers)){
  if(!candidate) continue;
  const selector='[data-list-item][data-producer='+CSS.escape(producer)+'][data-number="'+CSS.escape(candidate)+'"]';
  for(const row of content.querySelectorAll(selector)) rows.add(row);
  if(activeListCard()?.item?.matches(selector)) rows.add(activeListCard().item);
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
''', WorkPreview(r'''    row.querySelector('[data-label="Item"] > .list-type')?.before(flag);
'''), r'''   }
  }
  syncPriorityButton(row,recordDetails(row)?.querySelector('[data-feedback-form]'));
 }
}
function beginPrioritySave(item,action){
 const {producer,number}=item.dataset;
 const previous=priorityBand(producer),oldNumber=priorityBandNumber(previous);
''', WorkPreview(r'''
 const detail=recordDetails(item);
 const starts=action==='top' && detail?.querySelector('[value="work-on-now"]');
 const state=item.dataset.state,marks=item.dataset.marks;
 const controls=starts ? detail.querySelectorAll('[value="work-on-now"],[value="add-to-queue"],[value="unpause"],.record-filter-row:has(.mockup-setting)') : [];
 if(starts){
  showListState(item,'Working',JSON.stringify(itemMarks(item.dataset).filter(mark=>mark!=='Paused')));
  for(const control of controls) control.hidden=true;
 }
'''), r''' const preview=action==='top' ? previewPriorityBand(item) : null;
 const rows=priorityRows(producer,[number,oldNumber]);
 rows.add(item);
 const syncRows=()=>syncPriorityRows(rows,priorityBandNumber(priorityBand(producer)));
 prioritySaves.add(producer);
 showPriorityBand(producer,preview);
 syncRows();
 return {
''', WorkPreview(r'''  starts, started:false,
'''), r'''  confirm(result){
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
''', WorkPreview(r'''
   if(starts && !saved && !this.started){
    showListState(item,state,marks);
    for(const control of controls) control.hidden=false;
   }
'''), r'''   prioritySaves.delete(producer);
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
 return activeListCard() && !clearsAwaitingSnapshot.has(activeListCard().item?.dataset.key);
}
const overlayParkRefreshes=new WeakSet();
function refreshAfterOverlayPark(){
 const item=activeListCard()?.item;
 if(saving || !item || !overlayParkRefreshes.has(item) || dateTimePickerOpen(recordDetails(item))) return;
 overlayParkRefreshes.delete(item);
 void pageRefresh.refresh(true);
}
// A failed batch needs the complete page even if an editor holds the first retry.
const recoveryEditor=new MutationObserver(()=>{
 if(listEditorOpen()) return;
 recoveryEditor.disconnect();
 if(refreshNeeded && pendingStudioRows.size) refreshAfterListSave(false);
});
function editorHoldsRefresh(){
 const editing=listEditorOpen();
 if(editing && refreshNeeded && pendingStudioRows.size)
  recoveryEditor.observe(document.body,{subtree:true,childList:true,attributes:true,attributeFilter:['hidden']});
 else recoveryEditor.disconnect();
 return editing;
}
function refreshAfterListSave(needed){
 refreshNeeded ||= needed;
 if(saving || (refreshNeeded && pendingStudioRows.size && editorHoldsRefresh())) return;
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
const logFolds = createCountedFolds(button => recordFromDetail(button)?.dataset.key);
const failedTitles=new Map(),failedDescriptions=new Map();
const drafts=new Map(),agentDrafts=new Map(),retainedRows=new Set(),linkedReviewDrafts=new Map();
const studioDraftKey='studio-words:'+location.pathname;
const hasText=draft=>Boolean(draft?.words?.trim() || draft?.schedule?.words?.trim());
// The browser stored this answer, so the question of the agent has no more work for nate. A failed save shows it again.
const answersQuestion=draft=>Boolean(draft?.sending && draft.stored && !draft.unsaved && draft.answer!=='question');
// An answer that waits for its save counts as given. The words of a refused answer have no question.
function waitsForAnswer(item){
 const forms=[...recordDetails(item).querySelectorAll('[data-agent-reply]')];
 return !forms.length || forms.some(form=>!form.refused && !answersQuestion(agentDrafts.get(item.dataset.key+'/'+form.dataset.agentReply)));
}
function* draftKeys({unsentOnly=false}={}){
 yield* failedTitles.keys();
 yield* failedDescriptions.keys();
 // A saved Not fixed request holds its words until the delivery ends.
 for(const [key,draft] of drafts) if(hasText(draft) && !repairRequests.holds(key,draft)) yield key;
 for(const [key,draft] of agentDrafts) if(hasText(draft) && !(unsentOnly && answersQuestion(draft))) yield key.slice(0,key.lastIndexOf('/'));
 for(const map of [reviewDrafts,linkedReviewDrafts]){
  for(const [key,{edit}] of map) if(edit?.draft.feedback?.trim() || edit?.draft.later) yield edit.itemKey ?? key;
 }
}
function sequenceHasWords(item){
 return Boolean(recordDetails(item)?.querySelector('[data-link-add]:not([hidden]) [data-link-add-input]')?.value.trim());
}
const rowHasWords=row=>Boolean(row && itemHasWords(row.dataset.key));
function itemHasWords(itemKey,options){
 for(const key of draftKeys(options)) if(key===itemKey) return true;
 const open=tableView.openItem;
 return open?.dataset.key===itemKey && sequenceHasWords(open);
}
function releaseDraftRows(){
 for(const key of retainedRows){
  const row=rowIn(content,key);
  if(rowHasWords(row)) continue;
  retainedRows.delete(key);
  if(tableView.openItem===row) tableView.closeCard(key);
  row?.remove();
  closedPending=pendingClosedRows(content);
  if(closedPending.length) closedRowsVersion=null;
  tableView.replace();
  tableView.apply(false);
 }
}
reviewDraftsChanged=()=>queueMicrotask(releaseDraftRows);
const sentWords=[];
try{
 const saved=JSON.parse(sessionStorage.getItem(studioDraftKey) || '{}');
 sentWords.push(...saved.sent ?? []);
 for(const [key,draft] of saved.words ?? []){
  if(draft.schedule?.requestId){
   sentWords.push([key,draft.schedule,'schedule']);
   delete draft.schedule;
  }
  if(draft.requestId){
   sentWords.push([key,{requestId:draft.requestId,words:draft.words},'words']);
   delete draft.requestId;
   draft.words='';
  }
  if(hasText(draft)) drafts.set(key,draft);
 }
 for(const [key,draft] of saved.agents ?? []){
  if(draft.requestId) sentWords.push([key,draft,'agents']);
  else agentDrafts.set(key,draft);
 }
 for(const [kind,map] of [['review',reviewDrafts],['linked',linkedReviewDrafts]]){
  for(const [key,edit] of saved[kind] ?? []){
   if(edit.requestId) sentWords.push([key,edit,kind]);
   else map.set(key,{edit,message:''});
  }
 }
}catch{}
addEventListener('pagehide',()=>{
 const edits=map=>[...map].filter(([,record])=>record.edit?.draft.feedback || record.edit?.draft.later)
  .map(([key,{edit}])=>[key,edit]);
 const fields=map=>[...map].filter(([,draft])=>hasText(draft)).map(([key,{words,stamp,schedule,requestId,error,scheduleError}])=>
  [key,{words,stamp,schedule,requestId,error:map===drafts ? error : undefined,scheduleError}]);
 try{sessionStorage.setItem(studioDraftKey,JSON.stringify({sent:sentWords,words:fields(drafts),agents:fields(agentDrafts),
  review:edits(reviewDrafts),linked:edits(linkedReviewDrafts)}));}catch{}
});
function drawItemDraft(item){
 const detail=recordDetails(item);
 if(!detail?.querySelector('[data-list-item-content]')) return;
 const words=drafts.get(item.dataset.key)?.words;
 const copy=detail.querySelector(':scope>label>[data-review-draft]');
 if(!words || detail.querySelector('[data-feedback-form] textarea[name="words"]')){
  copy?.parentElement.remove();
  return;
 }
 if(copy){copy.value=words;return;}
 const label=document.createElement('label'),field=document.createElement('textarea');
 label.textContent='Your unsaved words';
 field.value=words;field.readOnly=true;field.dataset.reviewDraft='';
 label.append(field);detail.append(label);
}
function studioCopies(key,...extra){
 return [...new Set([rowIn(content,key),activeListCard()?.item,activeDialogCard?.returnEditor?.card.item,
  activeDialogCard?.previousList?.card.item,...extra])].filter(item=>item?.dataset.key===key && recordDetails(item)?.querySelector('[data-list-item-content]'));
}
// A request can outlive the window that sent it. A row and a window can also send at the same time.
const waitingForWords=new Set();
function drawWordsWait(key,form,question=''){
 const waiting=[...waitingForWords].some(send=>send.key===key && send.question===question);
 const selector=question ? '[data-studio-question-card="'+CSS.escape(question)+'"] [data-review-form]' : '[data-feedback-form]';
 const copies=studioCopies(key).map(item=>recordDetails(item).querySelector(selector));
 for(const copy of new Set([form,...copies])){
  const line=copy?.querySelector('[data-save-wait]');
  if(line) showActionFailure(line,waiting ? heldFetch.closedText : '');
 }
}
function startWordsWait(key,form,question=''){
 const send={key,question};
 waitingForWords.add(send);
 drawWordsWait(key,form,question);
 return ()=>{waitingForWords.delete(send);drawWordsWait(key,form,question);};
}
function showDraftInCopies(copies,draft,source){
 for(const item of copies){
  const form=recordDetails(item).querySelector('[data-feedback-form]');
  if(form===source) continue;
  form?.restoreWords?.(draft);
  drawItemDraft(item);
 }
}
function returnStudioWords([id,sent,kind],message){
 const key=sent.itemKey ?? (kind==='agents' ? id.slice(0,id.lastIndexOf('/')) : id);
 const copies=studioCopies(key);
 if(kind==='linked'){
  const record=returnReviewWords(linkedReviewDrafts,id,sent,message);
  for(const frame of reviewDialog.querySelectorAll('iframe')) frame.reviewDraft?.returned(id,record);
 }else if(kind==='review'){
  const record=returnReviewWords(reviewDrafts,id,sent,message);
  for(const item of copies) for(const form of recordDetails(item).querySelectorAll('[data-review-form]')){
   if(reviewFormKey(form)===id) showReturnedReview(form,record);
  }
 }else if(kind==='agents'){
  const words=appendWords(agentDrafts.get(id)?.words,sent.words);
  agentDrafts.set(id,{words,error:message});
  for(const item of copies){
   const form=recordDetails(item).querySelector('[data-agent-reply="'+CSS.escape(id.slice(key.length+1))+'"]');
   form?.restoreReply?.();
  }
 }else{
  const latest=drafts.get(key);
  const draft={...latest,stamp:(latest?.stamp ?? 0)+1,error:message,scheduleError:kind==='schedule'};
  if(kind==='schedule'){
   draft.words??='';
   draft.schedule={...sent,...latest?.schedule,words:appendWords(latest?.schedule?.words,sent.words)};
   delete draft.schedule.requestId;
  }else{
   draft.words=appendWords(latest?.words,sent.words);
   // A newer save must not discard the returned words.
   delete draft.requestId;
  }
  drafts.set(key,draft);
  showDraftInCopies(copies,draft);
 }
 if(kind==='review' || kind==='agents') restoreMissingAnswers(copies[0]);
}
function giveBackWords(entry,message){
 returnStudioWords(entry,message);
 saveOutbox.refusalShown(entry[1].requestId);
 loadDraftRows();
 tableView.apply(false);
}
const studioCardHost=window.frameElement?.hasAttribute('data-studio-card-host');
const refusedPressPaths=[...waitingPressPaths.list,...waitingPressPaths.go,
 waitingPressPaths.card,waitingPressPaths.review,waitingPressPaths.clear];
/** Read one refusal at a time. Leave each record until the page shows its reason. */
function returnRefusals(){
 const card=studioCardHost && activeListCard()?.item;
 if(studioCardHost && !recordDetails(card)?.querySelector('[data-list-item-content]')) return;
 for(const path of refusedPressPaths) for(const refusal of saveOutbox.refusals(path)){
  const press=waitingPress(refusal);
  if(!press || saveOutbox.handlesRefusal(refusal.id) || saveOutbox.handlesRefusal(refusal.hold)) continue;
  const index=sentWords.findIndex(([,sent])=>sent.requestId===refusal.id);
  if(!studioCardHost && index>=0) continue;
  if(studioCardHost && resolveListKey(content,press.item)!==card.dataset.key) continue;
  saveOutbox.readHere(refusal.id,window)(refusal.response);
  const reason=refusal.reason || reviewUnreadableSave;
  if(index>=0){
   const [key,sent,kind]=sentWords[index];
   const returned=waitingPressPaths.go.includes(path) &&
    ('\n\n'+(drafts.get(key)?.words ?? '').trim()+'\n\n').includes('\n\n'+sent.words.trim()+'\n\n');
   giveBackWords(returned ? [key,{...sent,words:''},kind] : sentWords[index],reason);
   sentWords.splice(index,1);
  }else showRefusal(press,refusal,reason);
 }
}
function showRefusal(press,{path,body},reason){
 const key=resolveListKey(content,press.item),words=press.words.trim(),isGo=waitingPressPaths.go.includes(path);
 if(press.tag){
  const newer=tagDrafts.get(key)?.text;
  if(!newer) tagDrafts.set(key,{text:press.tag});
  const message=reason+' You wrote: “'+press.tag+'”';
  tagErrors.set(key,{action:press.value,message:newer && newer!==press.tag ? message : reason,
   hiddenMessage:'Item '+key.split('/L').at(-1)+': '+message});
  syncTagEditors(key);
  tableView.showHiddenActionResults();
  saveOutbox.refusalShown(press.id);
  return;
 }
 if(press.edits){
  const edits=press.value==='edit-title' ? failedTitles : failedDescriptions;
  edits.set(key,{id:press.id,draft:press.words,message:reason});
  for(const item of studioCopies(key)) restoreEditors(item);
  loadDraftRows();
  tableView.apply(false);
  return;
 }
 // The browser keeps the words of a Go until they arrive, so their notice shows this reason.
 const fields=new URLSearchParams(body);
 const kept=isGo && fields.get('delivery-mode')!=='retry' && unresolvedActionWords.get(key)?.get(goWordsId(fields));
 if(kept){
  kept.refused=reason;
  unsentGoNotice(rowIn(content,key) ?? {dataset:{key,number:key.split('/L').at(-1)}},kept,reason);
  return;
 }
 if(words && press.composer && !isGo){
  const draft=drafts.get(key);
  const returned=draft?.words===press.words ? '' : press.words;
  giveBackWords([key,{words:returned,requestId:press.id},'words'],reason);
  return;
 }
 const number=key.split('/L').at(-1),label=key ? 'Item '+number : 'Close item';
 const message=reason+(words ? ' You wrote: “'+words+'”' : '');
 const item=rowIn(content,key) ?? {dataset:{key,number},querySelector:()=>null};
 const questionKey=!isGo && path!==waitingPressPaths.clear && press.answer || undefined;
 const view=studioCardHost ? activeListCard().view : tableView;
 view.showActionResult(item,undefined,label,{kind:'failure',message,questionKey,action:press.value,
  hiddenMessage:label+': '+message,onSaved:()=>saveOutbox.refusalShown(press.id)});
}
function restoreStudioDrafts(){
 let owner=window;
 try{if(window.top.saveOutbox===saveOutbox) owner=window.top;}catch{}
 owner.addEventListener('console-refusal-ready',returnRefusals);
 addEventListener('pagehide',()=>owner.removeEventListener('console-refusal-ready',returnRefusals));
 if(studioCardHost) return;
 repairRequests.followStored();
 queueMicrotask(returnRefusals);
 followSentWords(sentWords,(entry,message)=>{
  if(message!==null) giveBackWords(entry,message);
 });
 loadDraftRows();
}
const syncOpenForm=()=>recordDetails(tableView.openItem)?.querySelector('[data-feedback-form]')?.syncRepair?.();
// A row that stays for its words shows the state from before the item closed. Read it again when its card is not open.
const needsClosedRow=row=>retainedRows.has(row.dataset.key) && row.dataset.state!=='Closed' && row!==tableView.openItem;
function loadDraftRows(){
 for(const key of new Set(draftKeys())){
  const row=rowIn(content,key);
  if(!pendingStudioRows.has(key) && (!row || needsClosedRow(row)) && !missingRows.has(key)){
   missingRows.set(key,'');
   void resolveMissingRow(key);
  }
 }
}

const repairRequests=(()=>{
 const records=new Map(),active=new Set();
 const namespace=location.origin+'/console/list-not-fixed-v1/';
 let readable=true;
 function restore(key,serialized){
  if(serialized===null){records.delete(key);return;}
  const record=JSON.parse(serialized);
  if(typeof record?.payload?.body!=='string' || typeof record.payload.request!=='string' ||
     !/^[a-f0-9]{24}$/.test(record.hold) || typeof record.draft?.words!=='string') return;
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
  syncOpenForm();
 });
 function stored(key){
  if(readable) try{restore(key,sessionStorage.getItem(namespace+key));}catch{readable=false;}
  return records.get(key);
 }
 function save(key,record){
  if(readable) try{sessionStorage.setItem(namespace+key,JSON.stringify(record));}catch{readable=false;}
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
  try{sessionStorage.removeItem(namespace+key);}catch{readable=false;}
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
  const response=await fetch(url+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  return response.ok ? await response.json() : null;
 }
 function begin(key,body,receiver,draft){
  const existing=stored(key);
  const draftFields={words:draft.words,until:draft.until,stamp:draft.stamp};
  if(existing){save(key,{...existing,draft:draftFields});return {payload:existing.payload,resume:true};}
  const payload={request:body.get('request'),body:body.toString(),receiver,words:draft.words,stamp:draft.stamp};
  save(key,{payload,hold:heldFetch.newId(),undoEndsRequest:true,accepted:false,draft:draftFields});
  return {payload,resume:false};
 }
 async function send(key,url,hold,resume,onStored){
  const record=records.get(key),id=record.payload.request;
  if(active.has(key)) throw new Error('This Not fixed request is still sending.');
  active.add(key);
  let holdId=record.hold,undoEndsRequest=record.undoEndsRequest,accepted=record.accepted;
  const body=new URLSearchParams(record.payload.body);
  let showSaved;
  const saved=new Promise(resolve=>{showSaved=resolve;});
  function accept(){
   if(!accepted){update(key,id,{accepted:true});accepted=true;}
  }
  function pending(result){
   if(receiptState(result,id)!=='accepted' || !result.delivery_pending) return false;
   accept();
   showSaved(result);
   return true;
  }
  async function reply(response){
   const result=await response.json().catch(()=>null);
   const state=receiptState(result,id);
   if(response.ok && (state==='accepted' || state==='delivered')){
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
    response.status>=400 && response.status<500 && !listHoldMissing(response,result);
   if(!accepted && (state==='refused' || refused)){
    complete(key,id,false);
    saveOutbox.refusalShown(holdId);
    return {refusal:result?.reason || reviewUnreadableSave};
   }
   return {error:result?.reason || 'The Not fixed result is unavailable.'};
  }
  async function submit(){
   if(resume){
    let missing=false;
    if(!record.finished){
     try{
      const previous=await hold.resume(holdId,{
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
   const hasWords=Boolean(record.payload.words.trim());
   const response=await hold.post(url,{method:'POST',body,requestTimeoutSeconds:listRequestSeconds(),
    group:'item/'+key,itemName:listItemName(key),buttonName:'Not fixed',hasWords,
    allowUndo:!accepted,onPending:pending,onStored},record.payload.receiver,holdId);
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
 function holds(key,draft){
  const sent=records.get(key)?.payload;
  return Boolean(sent) && !draft.schedule?.words?.trim() && draft.words===sent.words;
 }
 // The repair already restored its draft. Claim the reply before the List reads other refusals.
 function followStored(){
  for(const [key,{hold,payload,finished}] of records){
   if(finished || !saveOutbox.has(hold) || saveOutbox.handlesRefusal(hold)) continue;
   const receive=saveOutbox.readHere(hold,window);
   void (async()=>{
    const response=receive(await saveOutbox.resumeHold(hold));
    if(response.ok || response.headers.get('X-Send-Hold-Outcome')==='missing') return;
    if(records.get(key)?.hold!==hold) return;
    const result=await response.json().catch(()=>null);
    complete(key,payload.request,false);
    const reason=response.headers.get('X-Send-Hold-Outcome')==='undone' ? new SendUndone().message :
     result?.reason || reviewUnreadableSave;
    const words=drafts.get(key)?.words?.includes(normalizeRepairWords(payload.words)) ? '' : payload.words;
    giveBackWords([key,{words,requestId:hold},'words'],reason);
    syncOpenForm();
   })();
  }
 }
 return {get:key=>records.get(key),sending:key=>active.has(key),holds,begin,rememberDraft,send,followStored};
})();
const unparkMessages={
 cleared:'Unparked',
 cleared_newer_parking_active:'The original Unpark cleared parking. A newer parking time is active',
 expired:'Parking time already expired',
 no_active_parking:'No active parking time to clear',
};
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
let rowSearch=null,rowSearchRead=null;
function rowSearchValues(data){
 return rowSearch?.version===content.dataset.rowSearchVersion ? rowSearch.values[data.key] : undefined;
}
function loadRowSearch(active){
 const url=content.dataset.rowSearchUrl,version=content.dataset.rowSearchVersion;
 const nextStep=content.querySelector('thead th:last-child [data-sort]')?.parentElement;
 if(!url || rowSearchRead || rowSearch?.version===version ||
    !(active.query || closedRowsLoaded && nextStep?.getAttribute('aria-sort')!=='none')) return;
 rowSearchRead=(async()=>{
  try{
   const response=await fetch(url,{cache:'no-store',signal:listRequestSignal()});
   if(!response.ok) return;
   const values=await response.json();
   if(version!==content.dataset.rowSearchVersion) return;
   rowSearch={version,values};
   tableView.preserveRecordRowTop(()=>tableView.apply(false));
  }catch(_){}finally{rowSearchRead=null;}
 })();
}
function matchesWords(data,search){
 if(data.investigations){
  for(const source of data.investigations.split('\n')){
   const slash=source.lastIndexOf('/'),owner=source.slice(0,slash),number=source.slice(slash+1);
   if([number,owner,source,owner+' '+number,number+' '+owner].includes(search)) return true;
  }
 }
 // Most short searches match the title. Avoid reading the other fields for these rows.
 if(data.title?.includes(search)) return true;
 const {reply,hiddenState,marks}=rowMarks(data);
 const state=reply?.[0] ?? primaryMark(data.state,marks) ?? hiddenState ?? data.state;
 const text=field=>field==='parkingLabel' ? (isParked(data) ? parkedSearchLabel : '') :
  field==='state' ? stateSearchText[state] :
  field==='marks' ? marks.map(mark=>markSearchText[mark]).join(' ') :
  field==='requestWords' ? rowSearchValues(data)?.[0] ?? data[field] ?? '' : data[field] || '';
 return searchFields.some(([field,pattern])=>pattern && text(field).includes(search.replace(pattern,''))) ||
  fuzzyMatches(search,searchFields.map(([field])=>text(field)));
}
let listSearchQuery='';
// Read the selection before the rows move. A later read forces a layout.
function selectedListText(){
 const selection=getSelection();
 return selection?.isCollapsed ? null : selection;
}
function listHighlighter(selection=selectedListText(),query=listSearchQuery){
 const mark=fuzzyHighlighter(listSearchQuery,foldSearchCharacter,selection);
 const digits=query.replace(searchNumberPrefix,'');
 function number(element){
  mark(element,digits!==query && element.textContent.includes(digits) ? digits : query);
 }
 function fields(scope,selector){
  for(const field of scope.querySelectorAll(selector)) mark(field,query);
 }
 return {number,fields};
}
// Measure only after a scroll. At the top, allow for the shortest row and the next few rows.
const minimumSearchRowHeight=44,searchMargin=4;
let searchRows=[],searchTop=0;
const markedItems=new Set();
function updateSearchWindow(selection=selectedListText(),moved=false){
 const rows=pendingStudioRows.size ? searchRows.filter(row=>!row.anchor || row.loaded) : searchRows;
 const rowAt=index=>rows[index].loaded ?? rows[index];
 let first=0,last=rows.length;
 if(searchTop>0){
  while(first<last){
   const middle=(first+last)>>>1;
   if(rowAt(middle).getBoundingClientRect().bottom<0) first=middle+1;
   else last=middle;
  }
 }
 const visible=new Set();
 const end=Math.min(rows.length,first+Math.ceil(innerHeight/minimumSearchRowHeight)+searchMargin);
 for(let i=Math.max(0,first-searchMargin);i<end;i++) visible.add(rowAt(i));
 if(listSearchQuery){
  if(tableView.openItem) visible.add(tableView.openItem);
  const card=activeListCard()?.item;
  if(card) visible.add(card);
 }
 const clear=listHighlighter(selection,'');
 for(const row of markedItems){
  if(visible.has(row)) continue;
  if(row.isConnected) highlightItemFields(row,clear);
  markedItems.delete(row);
 }
 const highlight=listHighlighter(selection);
 for(const row of visible) if(!moved || !markedItems.has(row)) markListItem(row,highlight);
}
function moveSearchWindow(){
 searchTop=scrollY;
 if(listSearchQuery) updateSearchWindow(selectedListText(),true);
}
addEventListener('scroll',moveSearchWindow,{passive:true});
addEventListener('resize',moveSearchWindow);
function markListItem(item,highlight=listHighlighter()){
 markedItems.add(item);
 highlightItemFields(item,highlight);
}
function highlightItemFields(item,highlight){
 const row=item.querySelector('.list-row');
 highlight.number(row.querySelector('.list-toggle-number'));
 for(const number of row.querySelectorAll('.wait-item .stop-number a')) highlight.number(number);
 highlight.fields(row,'[data-wait-title]');
 highlight.fields(row,'[data-label="Item"] strong,.list-owner-name,[data-label="State"] .list-state');
 const detail=recordDetails(item);
 if(detail?.firstChild) highlight.fields(detail,'[data-description-text] > *');
}
function markOrgSearch(org,highlight=listHighlighter()){
 for(const row of org.querySelectorAll('[data-org-row]')){
  highlight.number(row.querySelector('.org-num'));
  highlight.fields(row,'.org-title,.org-item .list-state');
 }
}
function hasUnreadReply(data){
 return data.unreadAnswer==='true' || data.unreadChange==='true';
}
function syncSuggestedAction(item,form){
 const data=item.dataset;
 const worksShown=Boolean(form.querySelector('[value="works"]:not([hidden])') &&
  !form.querySelector('.list-repair-actions[hidden]'));
 const unread=Boolean(form.querySelector('[value="read"]')) && (data.unread==='true' || hasUnreadReply(data));
 const action=suggestedActions[data.state]?.[Number(worksShown)][Number(unread)];
 for(const button of form.querySelectorAll('button:is([value="read"],[value="works"])')){
  button.toggleAttribute('data-suggested',button.value===action);
 }
}
function lastStateBadge(cell){
 return [...cell.querySelectorAll(':scope > .list-state,:scope > [data-item-step]')].at(-1);
}
function syncNewAnswer(item){
 const state=item.querySelector('.list-row [data-label="State"]');
 const answerMark=state.querySelector('[data-new-answer]');
 if(showsNewAnswer(item.dataset)){
  if(!answerMark){
   const after=state.querySelector('[data-list-waits]') ?? lastStateBadge(state);
   after.insertAdjacentHTML('afterend',newAnswerMarkup);
  }
 }else answerMark?.remove();
}
function syncUnread(item,form,unread,unreadSort){
 item.dataset.unread=String(unread);
 const sortValues=JSON.parse(item.dataset.sortValues);
 sortValues[7]=Math.max(unread ? unreadSort : 0,Number(item.dataset.changeAnswerTime || 0));
 item.dataset.sortValues=JSON.stringify(sortValues);
 syncNewAnswer(item);
 if(!form) return;
 const read=form.querySelector('[value="read"]');
 const canRead=item.dataset.state==='Closed' ? item.dataset.replyChip==='answered' :
  Boolean(form.elements.change_read) || (item.dataset.questionItem!==undefined ? questionNeedsRead(item.dataset)
  : form.hasAttribute('data-waiting-actions')
   ? unread && (item.dataset.unreadDelivery==='true' || item.dataset.unreadAnswer==='true')
   : unread || hasUnreadReply(item.dataset));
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
const approvalStates=new WeakMap();
const answerNotices=new Map();
function restoreMissingAnswers(item){
 const detail=recordDetails(item);
 const box=detail?.querySelector('[data-feedback-form] textarea[name=words]');
 if(!box) return;
 const key=item.dataset.key;
 for(const [id,draft] of agentDrafts){
  if(!id.startsWith(key+'/') || draft.sending || draft.requestId ||
     detail.querySelector('[data-agent-reply="'+CSS.escape(id.slice(key.length+1))+'"]')) continue;
  returnStudioWords([key,draft,'words'],draft.error);
  agentDrafts.delete(id);
 }
 for(const [id,{edit,message}] of reviewDrafts){
  if(edit?.itemKey!==key || edit.requestId || !edit.draft.feedback ||
     detail.querySelector('[data-studio-question-card="'+CSS.escape(id)+'"],[data-studio-change="'+CSS.escape(id)+'"]')) continue;
  document.movePastedPictures?.('words-'+id,box);
  returnStudioWords([key,{words:edit.draft.feedback},'words'],message || tableView.actionNotice(item,id));
  reviewDrafts.delete(id);
 }
}
function restoreAnswerFailures(rows=content.querySelectorAll('[data-answer-failures]')){
 for(const row of rows){
  for(const [ask,message] of Object.entries(JSON.parse(row.dataset.answerFailures ?? '{}'))){
   // The notice of words that the server does not have stays, because only checkGoWords can end it.
   // While the page sends the words again, the card shows the pending text.
   if([...(unresolvedActionWords.get(row.dataset.key)?.values() ?? [])].some(record=>record.go && record.data.get('ask')===ask &&
    (record.sending || !message && (record.unsaved || record.lost==='unsent')))) continue;
   if(message || answerNotices.get(row.dataset.key)?.get(ask)?.saved) answerNotice(row,message,true,ask,true);
  }
 }
}
''' + sequence_view.SCRIPT, WorkPreview(plan_panel.SCRIPT), r'''function installListDetail(item,view=tableView){
  const detail=recordDetails(item);
  if(!detail.childNodes.length || detail.querySelector('[data-list-loading]')){
   void loadListDetail(item,view);return;
  }
  const key=item.dataset.key,controls=detail.querySelector('[data-draft-controls]')?.content;
  if(controls && rowHasWords(item)){
   const panel=detail.querySelector('[data-list-item-content]');
   if([...linkedReviewDrafts.values()].some(record=>record.edit?.itemKey===key))
    panel.append(controls.querySelector('[data-list-review-links]'));
   if(hasText(drafts.get(key)) || [...agentDrafts.keys()].some(id=>id.startsWith(key+'/')) ||
      [...reviewDrafts.values()].some(record=>record.edit?.itemKey===key)){
    const composer=controls.querySelector('[data-feedback-form]');
    panel.querySelector('[data-feedback-form]')?.remove();
    panel.append(composer);
   }
   detail.querySelector('[data-draft-controls]').remove();
  }
  approvalStates.get(view===tableView ? item : rowIn(content,item.dataset.key))?.sync(item);
  placeAnswerNotice(item.dataset.key);
  for(const reply of detail.querySelectorAll('[data-agent-reply]')) bindAgentReply(reply,item,view);
  hidePendingPictureRows(detail);
  if(listSearchQuery) markListItem(item);
  const form=detail.querySelector('[data-feedback-form]');
  installSequence(detail,view);
  keepSequenceState(item,view);
  if(!form){
   bindActionWordsRetries(item,view);
   const notice=detail.querySelector('[data-send-status]');
   if(notice) showActionFailure(notice,view.actionNotice(item));
  }
  void restoreSavedWordsRetries(item,detail.querySelector('[data-saved-words-retries]'),undefined,view);
  if(form && !form.retainDraft) bindFeedbackForm(form,view);
  restoreMissingAnswers(item);
  if(item.hasAttribute('data-focus-answer')){
   const source=item.dataset.focusAnswer;
   const target=source && detail.querySelector('[data-studio-question-card="'+CSS.escape(source)+'"]');
   form?.querySelector('textarea[name=words]')?.focus();
   if(target) focusQuestionAnswer(target);
   delete item.dataset.focusAnswer;
  }
  for(const card of detail.querySelectorAll('[data-studio-question-card]')) if(!card.dataset.loaded) void loadStudioQuestion(item,card,view);
  for(const card of detail.querySelectorAll('[data-studio-change]')) bindLinkedChange(card,view);
  drawItemDraft(item);
  restoreEditors(item);
  if(view!==tableView && studioCardHost) returnRefusals();
  markSavedAnswers([item]);
  const old=detail.querySelector('[data-old-detail]');
  if(old) void replaceOldDetail(key,view,old);
}
const linkedChangeLoads=new WeakMap();
const linkedChangeForms=new WeakSet();
// A verdict shows at the press. A card that loads during the save shows the same verdict.
const pendingChangeVerdicts=new Map();
const changeFailures=new Map();
function setChangeFailure(key,failure){
 if(failure) changeFailures.set(key,failure);
 else changeFailures.delete(key);
 for(const card of changeCards(key)) linkedChangeLoads.get(card)?.showFailure(failure);
}
const feedbackRows=new Map();
const changeFeedbackLine=''' + json.dumps(CHANGE_FEEDBACK_LINE) + r''';
const changeFeedbackStep=''' + json.dumps(the_list.CHANGE_FEEDBACK_STEP) + r''';
const changeRepairStep=''' + json.dumps(the_list.CHANGE_REPAIR_STEP) + r''';
function showFeedbackStep(row,html,sort){
 const values=JSON.parse(row.dataset.sortValues);
 row.querySelector('[data-label="Next step"]').innerHTML=html;
 values[6]=sort;
 row.dataset.sortValues=JSON.stringify(values);
}
function syncFeedbackRows(item,action,saved=false){
 if(!action.sendsFeedback && action.outcome!=='not works') return;
 const key=action.itemKey;
 const pending=[...pendingChangeVerdicts.values()].filter(press=>
  press.itemKey===key && (press.sendsFeedback || press.outcome==='not works'));
 const active=pending.some(press=>press.sendsFeedback && !press.undone);
 let group=feedbackRows.get(key);
 if(!group){
  if(!active) return;
  const {state,marks,needsMe}=item.dataset;
  const step=item.querySelector('[data-label="Next step"]').innerHTML;
  const sort=JSON.parse(item.dataset.sortValues)[6];
  group={before:{state,marks,needsMe,step,sort},rows:new Set(),savedStep:''};
  feedbackRows.set(key,group);
 }
 if(saved) group.savedStep=action.sendsFeedback ? changeFeedbackStep : changeRepairStep;
 if(!pending.length) feedbackRows.delete(key);
 const shownStep=active ? changeFeedbackStep : group.savedStep;
 for(const row of [item,rowIn(content,key),...studioCopies(key)]) if(row) group.rows.add(row);
 for(const row of group.rows){
  if(active) row.dataset.feedbackPending='true';else delete row.dataset.feedbackPending;
  if(shownStep){
   recordDetails(row)?.querySelector('.list-field-next_step')?.setAttribute('data-feedback-pending','');
   row.dataset.needsMe='false';
   showFeedbackStep(row,'<p>'+shownStep+'</p>',shownStep.toLowerCase());
   showListState(row,'Working',JSON.stringify(itemMarks(row.dataset).filter(mark=>mark!=='Needs me')));
  }else{
   const {state,marks,needsMe,step,sort}=group.before;
   recordDetails(row)?.querySelector('.list-field-next_step')?.removeAttribute('data-feedback-pending');
   showFeedbackStep(row,step,sort);
   if(needsMe===undefined) delete row.dataset.needsMe;else row.dataset.needsMe=needsMe;
   showListState(row,state,marks);
  }
 }
 tableView.applyAction();
}
const changeVerdictAction=button=>button.dataset.changeVerdict ?? button.dataset.changeOpen;
function changeVerdictBeforePress(card){
 const pressed=card.querySelector('.change-verdicts [aria-pressed=true]');
 return {pressed:pressed && changeVerdictAction(pressed),closed:!!card.querySelector('summary .change-closed'),
         feedback:!!card.querySelector('summary .change-feedback'),checking:!!card.querySelector('.change-check-pending')};
}
function showPendingVerdict(card,action){
 setChangeSaving(card,true);
 if(action.stored || action.sendsFeedback && !action.undone) showChangeVerdict(card,action);
}
function showChangeVerdict(card,{outcome,before,sendsFeedback},restoring=false){
 if(sendsFeedback){
  const title=card.querySelector('summary .list-chevron+span');
  const line=title.querySelector('.change-feedback');
  if(restoring && !before.feedback) line?.remove();
  else if(!line) title.insertAdjacentHTML('beforeend',changeFeedbackLine);
  return;
 }
 const buttons=[...card.querySelectorAll('.change-verdicts button')];
 const selected=buttons.find(button=>changeVerdictAction(button)===outcome);
 if(!selected) return;
 const pressed=restoring ? before.pressed : outcome;
 for(const button of buttons) button.setAttribute('aria-pressed',String(changeVerdictAction(button)===pressed));
 card.querySelector('[data-change-open=validate]')?.classList.toggle('change-check-pending',restoring && before.checking);
 card.querySelector('summary .list-chevron+span').classList.toggle('change-closed',restoring ? before.closed : outcome==='works');
 const section=card.closest('.list-changes'),total=section.querySelectorAll('[data-studio-change]').length;
 section.querySelector(':scope>h3').textContent='Changes · '+section.querySelectorAll('.change-closed').length+' of '+total+' closed';
 const badge=card.querySelector('.studio-change-card .review-box-meta .list-state');
 if(!badge || !selected.dataset.changeBadge) return;
 // A collapsed change gets its first badge when a card opens. A dialog can copy that badge later.
 before.badge ??= {words:badge.textContent,open:badge.classList.contains('change-open')};
 badge.textContent=restoring ? before.badge.words : selected.dataset.changeBadge;
 badge.classList.toggle('change-open',restoring ? before.badge.open : outcome==='not works');
}
function setChangeSaving(card,saving){
 if(saving) card.dataset.changeSaving='true';else delete card.dataset.changeSaving;
 for(const button of card.querySelectorAll('[data-change-verdict]:not([aria-disabled=true])')) button.disabled=saving;
 const form=card.querySelector('[data-review-form]') ?? card.querySelector('[data-change-quick]');
 setCardSubmitting(form,saving);
 return form;
}
const changeCards=key=>document.querySelectorAll('[data-studio-change="'+CSS.escape(key)+'"]');
''' + page_frame.DETAIL_END_SCRIPT + r'''
// A 404 says that the record does not exist. The page repeats each other read that fails.
class DetailUnavailable extends Error {}
const detailRetryMs=2000;
async function readUntilLoaded(read,wanted){
 while(wanted()){
  try{return await read();}
  catch(error){if(error instanceof DetailUnavailable) throw error;}
  await new Promise(resolve=>setTimeout(resolve,detailRetryMs));
 }
 return null;
}
// A 202 means that the server still reads. Its header continues the same read in the next request.
async function continuedFetch(url,headers,wanted,whileWaiting=()=>{},send=fetch){
 headers={...headers,'X-Studio-Refresh':'new'};
 while(true){
  const signal=listRequestSignal();
  const response=await send(url,{cache:'no-store',signal,headers});
  if(response.status!==202) return {response,signal};
  if(!wanted()) return null;
  const continuation=response.headers?.get('X-Studio-Refresh');
  if(continuation) headers={...headers,'X-Studio-Refresh':continuation};
  await whileWaiting(response);
  await new Promise(resolve=>setTimeout(resolve,0));
  if(!wanted()) return null;
 }
}
async function readDetailAnswer(url,unavailable='The item is unavailable.'){
 const send=(address,options)=>readReviewPage(address,options,listRequestSignal);
 const {response}=await continuedFetch(url,{},()=>true,undefined,send);
 if(response.status===404) throw new DetailUnavailable(unavailable);
 if(!response.ok) throw new Error(unavailable);
 return {text:await readCompleteDetail(response,unavailable),headers:response.headers};
}
async function readStudioDetail(url,unavailable){return (await readDetailAnswer(url,unavailable)).text;}
function readLinkedChange(item,card){
 const query=new URLSearchParams({'change-card':card.dataset.studioChange,item:item.dataset.key});
 return readStudioDetail(actionPath+'?'+query,'The change could not load.');
}
function bindLinkedChange(card,view){
 const bound=linkedChangeLoads.get(card);
 if(bound){void bound.load();return;}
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
 const showPending=()=>{
  const pending=pendingChangeVerdicts.get(card.dataset.studioChange);
  if(pending){
   syncFeedbackRows(item,pending);
   showPendingVerdict(card,pending);
   if(pending.outcome==='question') showClosedNotes(item);
  }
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
   const wanted=()=>current() && details.open;
   const body=await readUntilLoaded(()=>readLinkedChange(item,card),wanted);
   if(body===null || !wanted()) return;
   view.preserveRecordRowTop(()=>{slot.innerHTML=body;});
   showPending();
   if(view!==tableView) nameOverlayFields(item);
   bindForm();
  }catch(error){
   if(current()) slot.textContent=error.message;
  }finally{
   if(slot.dataset.session===String(session)) delete slot.dataset.session;
  }
 };
 details.addEventListener('toggle',()=>void load());
 const notice=card.querySelector('[data-change-notice]');
 const showFailure=failure=>{
  showActionFailure(notice,failure?.reason);
  card.querySelector('[data-review-feedback-retry]')?.remove();
  if(failure?.retry) notice.after(feedbackRetryButton(failure.retry,data=>
   send(slot.querySelector('[data-review-form]') ?? quickForm,data)));
 };
 linkedChangeLoads.set(card,{load,showFailure});
 const quick=card.querySelectorAll('[data-change-verdict]:not([aria-disabled=true])');
 showPending();
 const send=async(form,data,button,control=button)=>{
  if(card.dataset.changeSaving || cardSubmitBlocked(form) || !active()) return;
  const key=card.dataset.studioChange;
  const failure={};
  const reportFailure=reason=>{
   failure.reason=reason;
   setChangeFailure(key,failure);
  };
  // Only an unconfirmed save or Undo uses this callback. Undo belongs to the original card.
  const showNotice=reason=>reviewUnprovedReason(reason) ? reportFailure(reason) : showActionFailure(notice,reason);
  const thumbDown=control?.dataset.changeVerdict==='not works';
  const retrying=data.has('feedback_retry');
  const feedback=thumbDown && recordDetails(item).querySelector('[data-feedback-form]');
  const itemWords=feedback ? feedback.captureWords?.() : null;
  if(thumbDown) data.set('feedback',itemWords?.words ?? '');
  const draft=thumbDown ? undefined :
   retrying || form===quickForm ? reviewDrafts.get(key)?.edit : rememberReviewDraft(form,true);
  const itemKey=item.dataset.key;
  const action={itemKey,outcome:data.get('outcome'),before:changeVerdictBeforePress(card),stored:false};
  const shownReplies=answerRequest(itemKey,item);
  action.sendsFeedback=action.outcome==='feedback' && !retrying;
  const updateNotes=()=>{if(action.outcome==='question') showClosedNotes(item);};
  let refresh=false,saved=false;
  const showAll=(stored=true)=>{
   action.stored=stored;
   action.undone=false;
   pendingChangeVerdicts.set(key,action);
   syncFeedbackRows(item,action);
   updateNotes();
   for(const shown of changeCards(key)) showPendingVerdict(shown,action);
  };
  const restoreVerdict=()=>{
   if(!action.stored && !action.sendsFeedback) return;
   for(const shown of changeCards(key)) showChangeVerdict(shown,action,true);
   action.stored=false;
  };
  const endPending=(stored=saved)=>{
   if(pendingChangeVerdicts.get(key)!==action) return;
   pendingChangeVerdicts.delete(key);
   syncFeedbackRows(item,action,stored || action.repairSaved);
   // A saved question keeps its line until the new row arrives.
   if(!stored){updateNotes();restoreVerdict();}
  };
  const hold=holdCard(card,undefined,{hideDuringUndo:false,undoPressed(){
   action.undone=true;
   answer.undo();syncFeedbackRows(item,action);restoreVerdict();updateNotes();
   return ()=>{answer.repeat();showAll();};
  }});
  bindPictures(hold,window.selectPastedPictures?.(feedback ? feedback.elements.words : form.elements.feedback));
  const focus=control===document.activeElement ? control : null;
  startListSave();
  const answer=startAnswerRead(data,itemKey,shownReplies);
  setChangeFailure(key);
  const refused=async reason=>{
   refresh=true;
   endPending();
   reportFailure(reason);
   if(view!==tableView) await refreshRefusedListOverlay(item,view,{changeKey:key,reason,focus});
  };
  await saveReviewAction(data,{
   url:studioCardPath,form,hold,button,saveOnly:!button,
   filedReceipt:result=>result.sent_to && 'Sent to '+result.sent_to+'.'+
    (action.outcome==='feedback' ? ' The change comes back to you with their answer.' : ''),
   confirmItemWords:thumbDown ? ()=>itemWords?.clear() : undefined,itemDraft:itemWords,
   keepFeedbackRetry:data=>{failure.retry=data;},
   sending:showAll,
   confirmedSave:result=>{
    refresh=true;
    saved=true;
    endPending();
    if(draft) confirmReviewDraft(key,draft,confirmedReviewWords(data,result),form);
   },
   kept:()=>{
    refresh=true;
    endPending();
    return view===tableView ? undefined : refreshListOverlay(item,view,{focusButton:focus,changeKey:key});
   },
   saved:()=>view===tableView ? undefined : refreshListOverlay(item,view),
   failed:refused,recover:refused,unconfirmed:showNotice,undone:showNotice,
   deliveryFailed:async reason=>{
    refresh=true;
    if(saved){
     if(view!==tableView) await refreshListOverlay(item,view);
     const edit=reviewDrafts.get(key)?.edit;
     for(const shown of changeCards(key)){
      const current=shown.querySelector('[data-review-form]');
      if(current && edit && reviewFormEdits.get(current)!==edit){
       restoreReviewDraft(current,edit.draft);
       reviewFormEdits.set(current,edit);
      }
      showActionFailure(shown.querySelector('[data-change-notice]'),reason);
     }
     return;
    }
    action.repairSaved=action.outcome==='not works';
    reportFailure(reason);
   },
   displayFailed:()=>showActionFailure(notice,'Saved; the change could not refresh.'),
   foundSaved:()=>{
    if(changeFailures.get(key)===failure && reviewUnprovedReason(failure.reason)) setChangeFailure(key);
    refreshAfterListSave(true);
   },
   finished:(_conflict,result)=>{
    answer.finish(result,saved || result?.words_saved===true);
    saving--;
    endPending(saved || (action.sendsFeedback && result?.words_saved===true));
    // Retry sends saved feedback. The revision can stay the same, so the List can keep this card.
    const newVerdict=saved && !retrying && action.before.pressed!==action.outcome;
    if(!newVerdict && !pendingChangeVerdicts.has(key)) for(const shown of changeCards(key)){
     const form=setChangeSaving(shown,false);
     form.syncSendLabels?.();
    }
    refreshAfterListSave(refresh);
   },
  });
 };
 const sendQuick=button=>{
  const action=button.dataset.changeVerdict,form=slot.querySelector('[data-review-form]') ?? quickForm;
  const data=form===quickForm
   ? new URLSearchParams({...JSON.parse(quickForm.dataset.changeQuick),outcome:action,feedback:reviewDraftWords(card.dataset.studioChange)})
   : reviewActionData(form,action);
  void send(form,data,action==='not works' ? button : undefined,button);
 };
 for(const button of quick) button.addEventListener('click',()=>sendQuick(button));
 card.querySelector('[data-change-open="validate"]:not([aria-disabled=true])')?.addEventListener('click',async()=>{
  details.open=true;
  await load();
  const form=slot.querySelector('[data-review-form]');
  if(!form || !active()) return;
  form.querySelector('button[name="outcome"][value="validate"]')?.scrollIntoView({block:'nearest'});
  form.querySelector('textarea')?.focus({preventScroll:true});
 });
 showFailure(changeFailures.get(card.dataset.studioChange));
 void load();
}

function refreshQueuedWork(item,snapshot){
 const rank=item.querySelector('.list-row [data-list-rank]'),next=snapshot.querySelector('.list-row [data-list-rank]');
 if(!rank || !next) return;
 const state=row=>row.querySelector('.list-row [data-label="State"]');
 const lines=row=>[...state(row).querySelectorAll('[data-list-readiness],[data-start-delay-note],[data-list-waits]')];
 const before=lines(item),after=lines(snapshot);
 const values=JSON.parse(item.dataset.sortValues),value=JSON.parse(snapshot.dataset.sortValues)[8];
 if(rank.isEqualNode(next) && before.length===after.length && before.every((line,i)=>line.isEqualNode(after[i])) &&
    JSON.stringify(values[8])===JSON.stringify(value)) return;
 rank.replaceWith(next.cloneNode(true));
 for(const line of before) line.remove();
 const cell=state(item),anchor=cell.querySelector(':scope > :not(.list-state,[data-item-step],[data-plan-count])');
 for(const line of after) cell.insertBefore(line.cloneNode(true),anchor);
 values[8]=value;
 item.dataset.sortValues=JSON.stringify(values);
}

const itemReplyFields=['unreadChange','changeAnswerTime','unreadAnswer','unreadDelivery','openQuestion',
 'waitingForAnswer','openAsk','agentQuestion','workQuestion','openFollowup','replyChip','replyPill','conversationChip','hasConversation','questionUpdate',
 'questionReadUpdates','unparkReplyChip','unparkReplyPill','step'];
const itemStateFields=[...itemReplyFields,'needsMe','parked','askedAfterPark','unparkNeedsMe','unread','lateReason','itemType','questionItem',
 'undoPending','sortValues'];
function showStateTime(item,html){
 if(typeof html!=='string') return;
 const row=item.dataset.state==='Closed' && rowIn(content,item.dataset.key);
 const targets=row && row!==item && row.dataset.state==='Closed' ? [item,row] : [item];
 for(const target of targets){
  const stamp=target.querySelector('[data-list-state-time]');
  if(stamp && stamp.innerHTML!==html) stamp.innerHTML=html;
 }
}
function copyRowFields(from,to,names){
 for(const name of names){
  if(name in from.dataset) to.dataset[name]=from.dataset[name];
  else delete to.dataset[name];
 }
 showListState(to,from.dataset.state,from.dataset.marks,from.querySelector('[data-list-state-time]')?.innerHTML);
}
async function refreshListOverlay(item,view,{focusButton,changeKey,snapshot,current}={}){
 if(view.openItem!==item) return;
 const request=view.startItemRequest(item.dataset.key);
 if(snapshot){
  // The saved status belongs to one version of a Closed item; a reopened item has none.
  if('closedReviewVersion' in snapshot.dataset) item.dataset.closedReviewVersion=snapshot.dataset.closedReviewVersion;
  else delete item.dataset.closedReviewVersion;
  loadClosedReviews();
  const shown=recordDetails(item),incoming=recordDetails(snapshot);
  const previous=shown.querySelector('.list-changes'),next=incoming.querySelector('.list-changes');
  const previousLinks=itemLinksBox(shown),nextLinks=itemLinksBox(incoming);
  const form=shown.querySelector('[data-feedback-form]'),nextForm=incoming.querySelector('[data-feedback-form]');
  const answersChanged=form?.elements.change_read?.value!==nextForm?.elements.change_read?.value ||
   shown.querySelector('[data-unread-replies]')?.innerHTML!==incoming.querySelector('[data-unread-replies]')?.innerHTML;
  const changesChanged=previous?.dataset.changesRevision!==next?.dataset.changesRevision;
  const proseChanged=snapshot.dataset.listProseVersion!==item.dataset.listProseVersion;
  const linksChanged=previousLinks?.querySelector('[data-links-revision]')?.dataset.linksRevision!==
                     nextLinks?.querySelector('[data-links-revision]')?.dataset.linksRevision;
  const sequenceChanged=shown.querySelector('[data-sequence]')?.dataset.sequenceVersion!==
   incoming.querySelector('[data-sequence]')?.dataset.sequenceVersion;
  const asks=detail=>[...detail.querySelectorAll('[data-ask]')].map(box=>box.dataset.ask).join();
  const closedNote=detail=>detail.querySelector('[data-closed-note]')?.textContent;
  const questions=detail=>[...detail.querySelectorAll('.page-question[data-question]')].map(box=>box.dataset.question).join();
  const closedChanged=closedNote(shown)!==closedNote(incoming) ||
   (snapshot.dataset.state==='Closed' && questions(shown)!==questions(incoming));
  const replaceDetails=closedChanged || answersChanged || sequenceChanged || proseChanged || ''', WorkPreview(r'''
   (incoming.querySelector('[data-plan-items]') && snapshot.dataset.listCardVersion!==item.dataset.listCardVersion) ||
   '''), r'''asks(shown)!==asks(incoming);
  if(!replaceDetails){
   if(item.dataset.state==='Closed' && snapshot.dataset.state==='Closed')
    showStateTime(item,snapshot.querySelector('[data-list-state-time]')?.innerHTML);
   markSavedAnswers([item]);
  }
''', WorkPreview(r'''  if(!replaceDetails && snapshot.dataset.step!==item.dataset.step){
   if('step' in snapshot.dataset) item.dataset.step=snapshot.dataset.step;
   else delete item.dataset.step;
   showListState(item,snapshot.dataset.state,snapshot.dataset.marks,snapshot.querySelector('[data-list-state-time]')?.innerHTML);
  }
'''), r'''  if(!replaceDetails && !changesChanged && !linksChanged){
   refreshQueuedWork(item,snapshot);
   return;
  }
  const deferForField=()=>{
   if(!dateTimePickerOpen(shown)) return sequenceFieldHoldsRefresh(view);
   overlayParkRefreshes.add(item);
   return true;
  };
  if(deferForField()) return;
  if(next && (replaceDetails || changesChanged)){
   const opened=openLinkedChanges(previous);
   // Keep the current fields editable until the refreshed cards are ready.
   await Promise.all([...next.querySelectorAll('[data-studio-change]')]
    .filter(card=>opened.has(card.dataset.studioChange)).map(async card=>{
     card.querySelector('[data-change-card]').innerHTML=await readLinkedChange(item,card);
    }));
  }
  await waitForStudioPointerHold();
  if(!current() || !view.currentItemRequest(request) || deferForField()) return;
  const focused=document.activeElement;
  const readFocused=replaceDetails && focused===form?.querySelector('[value="read"]');
  const focusChanged=replaceDetails ? shown.contains(focused) :
   (changesChanged && previous?.contains(focused)) || (linksChanged && previousLinks?.contains(focused));
  const restoreFocus=focusChanged ? restoreFocusAfterRefresh() : null;
  const revision=replaceDetails || linksChanged ? snapshot.dataset.detailRevision : item.dataset.detailRevision;
  view.installOwnItemResult(request,revision,(row,detail)=>{
   refreshQueuedWork(row,snapshot);
   restoreLinkedChanges(next,openLinkedChanges(previous));
   if(replaceDetails){
    form?.retainDraft?.();
    rememberSequence(detail);
    detail.replaceChildren(...incoming.childNodes);
    logFolds.restore(detail);
    row.dataset.detailRevision=revision;
    row.dataset.listCardVersion=snapshot.dataset.listCardVersion;
    row.dataset.listProseVersion=snapshot.dataset.listProseVersion;
    copyRowFields(snapshot,row,itemReplyFields);
''', WorkPreview(r'''    if(detail.querySelector('[data-plan-items]')){
     showPlanCount(row.querySelector('.list-row [data-label="State"]'),snapshot.querySelector('[data-plan-count]')?.textContent);
    }
'''), r'''    syncUnread(row,null,snapshot.dataset.unread==='true',JSON.parse(snapshot.dataset.sortValues)[7]);
    installListDetail(row,view);
    return;
   }
   if(linksChanged){
    row.dataset.detailRevision=revision;
    row.dataset.listCardVersion=snapshot.dataset.listCardVersion;
    if(previousLinks) previousLinks.remove();
    if(nextLinks){
     detail.querySelector('[data-list-item-content]')?.before(nextLinks);
     hidePendingPictureRows(nextLinks);
    }
   }
   if(!changesChanged) return;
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
 const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
 if(!response.ok) throw new Error();
 const result=await response.json();
 const {detail_html:text}=result;
 const revision=result.detail_closed ? 'action:closed' : result.detail_revision;
 if(typeof revision!=='string' || typeof text!=='string') throw new Error();
 await waitForStudioPointerHold();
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
 else if(typeof result.item_state==='string'){
  applyListReply(item,result);
  showListState(item,result.item_state,result.item_marks,result.state_time_html);
 }
 installSavedListDetail(request,revision,text,{retainLinks:true},view);
 const control=focusID ? document.getElementById(focusID) :
  restoreButton && !changeKey ? detail.querySelector('button[name="action"][value="'+CSS.escape(focusButton.value)+'"]') : null;
 control?.focus({preventScroll:true});
}

async function refreshRefusedListOverlay(item,view,{changeKey,questionKey,reason,focus}={}){
 try{await refreshListOverlay(item,view,{focusButton:focus,changeKey});}
 catch(_){
  if(view.openItem!==item) return;
  const resultView=questionKey===undefined ? view : tableView;
  const message=(reason ?? resultView.actionNotice(item,questionKey))+' The item could not refresh.';
  if(changeKey){
   const notice=recordDetails(item).querySelector('[data-studio-change="'+CSS.escape(changeKey)+'"] [data-change-notice]');
   if(notice) showActionFailure(notice,message);
  }else resultView.showActionResult(item,undefined,'Item '+item.dataset.number,{kind:'failure',message,questionKey});
 }
}

function applyListReply(item,result){
 if(typeof result.needs_me==='string') item.dataset.needsMe=result.needs_me;
 if(typeof result.unpark_needs_me==='string') item.dataset.unparkNeedsMe=result.unpark_needs_me;
 if(typeof result.late_reason==='string') item.dataset.lateReason=result.late_reason;
''', WorkPreview(r''' if(typeof result.step==='string') item.dataset.step=result.step;
'''), r''' if(typeof result.reply_chip==='string') item.dataset.replyChip=result.reply_chip;
 if(typeof result.conversation_chip==='string') item.dataset.conversationChip=result.conversation_chip;
 if(typeof result.reply_pill==='string') item.dataset.replyPill=result.reply_pill;
}

function showListState(item,value,marks=item.dataset.marks,time){
 item.dataset.state=value;
 showStateTime(item,time);
 if(value==='Closed') showClosedNotes(item);
 if(marks!==undefined) item.dataset.marks=marks;
 if(value==='Closed' || ''', WorkPreview("item.dataset.itemType!=='plan' && "), r'''value==='Delivered') item.dataset.marks='[]';
 const cell=item.querySelector('.list-row [data-label="State"]');
 const {reply:visibleReply,hiddenState:hiddenStateMark,marks:shownMarks}=rowMarks(item.dataset);
 const primary=primaryMark(value,shownMarks);
 const pills=document.createDocumentFragment();
 if(primary || !hiddenStateMark){
  const pill=document.createElement('span');
  pill.className='list-state '+(visibleReply?.[1] ?? markTones[primary] ?? (''' + json.dumps(STATE_TONES) + r'''[value] || 'muted'));
  pill.textContent=''' + pill_text("visibleReply?.[0] ?? primary ?? value") + r''';
  pills.append(pill);
 }
''', WorkPreview(r''' cell.querySelector('[data-item-step]')?.remove();
 if(value==='Working' && !primary && !visibleReply && !hiddenStateMark && item.dataset.step){
  const step=document.createElement('span');
  step.className='list-step';
  step.dataset.itemStep='';
  step.textContent=item.dataset.step;
  pills.append(step);
 }
'''), r''' for(const mark of shownMarks){
  if(mark===primary || mark===newAnswerMark) continue;
  const pill=document.createElement('span');
  pill.className='list-state '+markTones[mark];
  pill.textContent=''' + pill_text("mark") + r''';
  pill.dataset.itemMark='';
  pills.append(pill);
 }
 cell.querySelectorAll(':scope > .list-state').forEach(pill=>pill.remove());
 cell.querySelector('small[data-late-reason]')?.remove();
 if(value==='Working' && item.dataset.lateReason){
  const late=document.createElement('small');
  late.className='warning';
  late.dataset.lateReason='';
  late.textContent=item.dataset.lateReason;
  pills.append(late);
 }
 cell.prepend(pills);
 const note=cell.querySelector('[data-state-note]');
 if(note) note.hidden=!shownMarks.includes(note.dataset.stateNote);
 const rank=item.querySelector('.list-row [data-queued-work]');
 const waits=cell.querySelector('[data-list-waits]');
 if(waits) waits.hidden=''', WorkPreview(r'''value!=='New' && value!=='Queued' && '''), r'''!itemMarks(item.dataset).includes('Blocked');
 syncNewAnswer(item);
 const sortValues=JSON.parse(item.dataset.sortValues);
 if(rank){
  rank.textContent=value==='Queued' ? rank.dataset.listRank : '';
  sortValues[8]=rank.textContent ? [Number(rank.textContent),sortValues[1]] : null;
  for(const line of cell.querySelectorAll('[data-list-readiness]'))
   line.hidden=value!=='Queued' || (line.hasAttribute('data-ready') && Boolean(hiddenStateMark));
 }
 sortValues[5]=(visibleReply?.[0] ?? primary ?? hiddenStateMark ?? value).toLowerCase();
 item.dataset.sortValues=JSON.stringify(sortValues);
 return cell;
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
 return item?.hasAttribute('data-question-item') &&
  (item.dataset.state!=='Closed' || questionNeedsRead(item.dataset));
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
function studioQuestionReadNeedsUpdate(item){
 if(!studioQuestionUpdateIsPending(item)) return false;
 const form=recordDetails(item).querySelector('[data-feedback-form]');
 const signed=form?.elements.request.value.match(/^[a-f0-9]{32}([a-f0-9]{64})?/);
 const accepted=JSON.parse(pendingStudioQuestionUpdate.latest.dataset.questionReadUpdates ?? '[]');
 return !signed || !accepted.includes(signed[1] ?? '');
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
 if(read) read.disabled=studioQuestionReadNeedsUpdate(item) || Boolean(read.form.dataset.sending);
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
 if(saving || unsavedItems().has(item.dataset.key) || !studioQuestionUpdateIsPending(item)) return;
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
function focusQuestionAnswer(card){
 const field=card.querySelector('textarea[name=feedback],textarea');
 if(field){
  delete card.dataset.focusPending;
  field.focus();
 }else card.dataset.focusPending='';
}
async function loadStudioQuestion(item,card,view){
 if(card.dataset.loaded==='loading') return;
 const session=view.openSession;
 const current=()=>view.openItem===item && view.openSession===session && card.isConnected;
 const query=new URLSearchParams({body:card.dataset.studioQuestionCard,item:item.dataset.key});
 const notice=card.querySelector('[data-send-status]');
 card.dataset.loaded='loading';
 try{
  const text=await readUntilLoaded(()=>readStudioDetail(studioCardPath+'?'+query),current);
  if(text===null) return;
  const template=document.createElement('template');
  template.innerHTML=text;
  const form=template.content.querySelector('[data-review-form]');
  if(!form) throw new Error('The item is unavailable.');
  if(!current()) return;
  view.preserveRecordRowTop(()=>card.replaceChildren(template.content));
  card.dataset.loaded='ready';
  if(view!==tableView) nameOverlayFields(item);
  bindStudioQuestion(item,card,form,view);
  markSavedAnswers([item]);
  if(card.hasAttribute('data-focus-pending')) focusQuestionAnswer(card);
 }catch(error){
  if(current()){
   showActionFailure(notice,tableView.actionNotice(item,card.dataset.studioQuestionCard) || error.message);
   if(view===tableView) tableView.showHiddenActionResults();
  }
 }finally{
  if(card.dataset.loaded==='loading') delete card.dataset.loaded;
 }
}
function bindStudioQuestion(item,card,form,view){
 const questionKey=card.dataset.studioQuestionCard;
 drawWordsWait(item.dataset.key,form,questionKey);
 const showNotice=text=>showActionFailure(card.querySelector('[data-send-status]'),text);
 showNotice(reviewDrafts.get(questionKey)?.message || tableView.actionNotice(item,questionKey));
 const send=async(action,data,_label,button)=>{
  if(view.openItem!==item || cardSubmitBlocked(form,view.rowFading(item.dataset.key))) return;
  const key=item.dataset.key;
  const draftKey=reviewFormKey(form);
  const submittedDraft=rememberReviewDraft(form,true);
  const asks=action==='question',closes=action==='answer' || asks;
  const resultItem=view===tableView ? item : rowIn(content,key) ?? item;
  const keepSequence=action==='answer' && (sequenceHasWords(item) ||
   resultItem!==item && resultItem===tableView.openItem && sequenceHasWords(resultItem));
  const staysInPlace=keepSequence || workQuestionKeepsRow(resultItem) ||
   (asks ? sendKeepsRow(resultItem) : studioQuestionKeepsRow(item,card));
  const preview=!staysInPlace && resultItem!==item ? holdCard(resultItem,()=>tableView.applyAction()) : null;
  const replyPill=resultItem.dataset.replyPill;
  const showPill=pill=>{
   for(const row of new Set([resultItem,item])){row.dataset.replyPill=pill;showListState(row,row.dataset.state);}
  };
  const showAnswer=()=>{
   hold.preview(card);
   if(closes) showPill('answering');
  };
  const returnAnswer=()=>{
   hold.restore();
   if(closes) showPill(replyPill);
  };
  const takeBack=()=>{
   answer.undo();
   if(staysInPlace) returnAnswer();
   if(!asks) return ()=>{answer.repeat();if(staysInPlace) showAnswer();};
   stops.askEnded(key,false);
   preview?.restore();
   tableView.applyAction();
   return ()=>{answer.repeat();stops.ask(key);if(staysInPlace) showAnswer();preview?.hide();};
  };
  let endUnsaved;
  const hold=holdCard(item,hidden=>{if(hidden) view.applyAction();},{hideDuringUndo:!staysInPlace,
   undoPressed:()=>endUnsaved ? undefined : takeBack()});
  followHold(key,hold,isUnsaved=>{
   if(isUnsaved===Boolean(endUnsaved)) return;
   if(isUnsaved){
    if(!staysInPlace){hold.restore();preview?.restore();}
    endUnsaved=takeBack();
    return;
   }
   endUnsaved();
   endUnsaved=undefined;
   if(!staysInPlace){hold.hide();preview?.hide();}
  });
  startListSave();
  const shownReplies=answerRequest(key,item);
  // The item closes at the press. Its row shows the result of the save.
  if(asks) view.closeCard(key);
  const submission=tableView.startAction(resultItem,{questionKey});
  const answer=startAnswerRead(data,key,shownReplies);
  let saved=false;
  showNotice('');
  if(asks){
   stops.ask(key);
   if(!staysInPlace) (preview ?? hold).hide();
   focusAfterAsk(key);
  }
  const refuse=async reason=>{
   answer.undo();
   // The reason stays above the rows when the item is closed or a different item is open.
   const label='Item '+item.dataset.number;
   tableView.showActionResult(resultItem,asks ? submission : undefined,label,
    {kind:'failure',message:reason,questionKey,hiddenMessage:label+': '+reason});
   if(view!==tableView && !asks){
    showNotice(reason);
    await refreshRefusedListOverlay(item,view,{questionKey});
   }
  };
  let endWait;
  const feedback=data.get('feedback'),choice=card.querySelector('input[name=choice]:checked');
  const typed=action==='answer' && !button?.hasAttribute('data-refusal-answer') &&
   feedback!==choice?.value && hasTypedWords(feedback);
  await saveReviewAction(data,{
   url:studioCardPath,form,hold,button,saveOnly:true,undoText:'Saving.',postFinished:()=>endWait?.(),
   sending:stored=>{
    setCardSubmitting(form,true);
    if(!stored){
     if(typed) endWait=startWordsWait(key,form,questionKey);
     return;
    }
    if(staysInPlace) showAnswer();
    else{hold.hide();preview?.hide();}
   },
   confirmedSave:result=>{
    saved=true;
    confirmReviewDraft(draftKey,submittedDraft,confirmedReviewWords(data,result),form);
    if(action==='answer' && result.words_saved && parent!==window) parent.postMessage('for-you-completed',location.origin);
   },
   kept:result=>{
    saved=true;
    if(closes && result.words_saved && parent!==window) parent.postMessage('for-you-completed',location.origin);
    return closes ? undefined : loadStudioQuestion(item,card,view);
   },
   saved:()=>closes ? undefined : loadStudioQuestion(item,card,view),
   refused:()=>{},
   failed:refuse,unconfirmed:asks ? refuse : showNotice,
   undone:message=>{
    showNotice(message);form.elements.feedback.focus({preventScroll:true});
   },
   displayFailed:()=>showNotice('Saved; the item could not refresh.'),
   foundSaved:result=>{
    if(asks && !result.words_saved) return;
    tableView.clearActionNotice(resultItem,questionKey,reviewUnprovedReason);
    if(asks){stops.ask(key);void stops.askEnded(key,true);}
    const notices='[data-studio-question-card="'+CSS.escape(questionKey)+'"] [data-send-status]';
    for(const notice of document.querySelectorAll(notices))
     if(reviewUnprovedReason(notice.textContent)) showActionFailure(notice);
    refreshAfterListSave(true);
   },
   recover:async reason=>{
    if(view===tableView && !asks) await loadStudioQuestion(item,card,view);
    await refuse(reason);
   },
   finished:(_conflict,result)=>{
    // The normal end of a save starts from the state after the press.
    if(saved) endUnsaved?.();
    answer.finish(result,saved && (result?.applied!==false || result?.words_saved===true));
    if(staysInPlace && !saved) returnAnswer();
    hold.restore();
    // After a save, the row stays away until the next refresh brings its saved state.
    if(staysInPlace){if(saved && action==='answer') card.remove();}
    else if(!saved) preview?.restore();
    else if(closes && !preview) holdCard(resultItem).hide();
    saving--;
    view.preserveRecordRowTop(()=>{
     if(saved && closes && !asks){
      if(!staysInPlace) view.closeCard(key,{focusShow:true});
     }else if(!saved && (asks || form.isConnected)){setCardSubmitting(form,false);form.syncSendLabels();}
     view.applyAction();
    });
    if(asks) void stops.askEnded(key,saved);
    refreshAfterListSave(saved);
   },
  });
 };
 bindReviewForm(form,{zone:()=>content.dataset.zone,settings:()=>JSON.parse(content.dataset.parking),send});
}
const listDetailRequests=new Map();
// The last details that this page read, with the newest at the end.
const keptListDetails=new Map(),keptListDetailCount=20;
function keepListDetail(key,detail,saveVersion){
 keptListDetails.delete(key);
 keptListDetails.set(key,{detail,saveVersion});
 if(keptListDetails.size>keptListDetailCount) keptListDetails.delete(keptListDetails.keys().next().value);
}
// A copy from before a save can show an item that the user answered.
function keptListDetail(key){
 const kept=keptListDetails.get(key);
 return kept?.saveVersion===listSaveVersion ? kept.detail : null;
}
// An old detail is a copy. The first element carries its revision until the page has the current detail.
function markOldDetail({html,revision}){
 const template=document.createElement('template');
 template.innerHTML=html;
 template.content.firstElementChild.dataset.oldDetail=revision;
 return template.innerHTML;
}
function requestListDetail(key,version,{copy=false}={}){
 if(copy) version+=':copy';
 const pending=listDetailRequests.get(key);
 if(pending) return pending.version===version ? pending.result :
  pending.result.catch(()=>{}).then(()=>requestListDetail(key,version,{copy}));
 const query=new URLSearchParams({item:key,detail:'1',...(copy ? {copy:'1'} : {})});
 const saveVersion=listSaveVersion;
 const result=Promise.resolve().then(async()=>{
  const {text,headers}=await readDetailAnswer(actionPath+'?'+query);
  const template=document.createElement('template');
  template.innerHTML=text;
  const body=template.content.querySelector('[data-list-card-detail]');
  if(!body?.firstElementChild) throw new Error('The item is unavailable.');
  const detail={html:body.innerHTML,revision:headers?.get('X-Detail-Revision') ?? '',old:headers?.get('X-Detail-Copy')==='1'};
  keepListDetail(key,detail,saveVersion);
  return detail;
 }).finally(()=>listDetailRequests.delete(key));
 listDetailRequests.set(key,{version,result});
 return result;
}
async function readListDetail(key,version){return (await requestListDetail(key,version)).html;}
const savedRefreshMessage='Saved; the item could not refresh.';
async function readSavedField(key,request,selector){
 const detail=document.createElement('template');
 detail.innerHTML=await readListDetail(key,'action:'+request).catch(()=>'');
 return detail.content.querySelector(selector);
}
function showLoadedDetail(item,view,detail,version){
 view.retainLoadedDetail?.(version,detail.html);
 view.presentItemRevision(item,version,renderListDetail(version,detail.html,{view}),{initial:true});
}
async function loadListDetail(item,view){
 const key=item.dataset.key,kept=keptListDetail(key);
 if(kept){showOldDetail(item,view,kept);return;}
 const session=view.openSession;
 const loading=document.createElement('p');
 loading.dataset.listLoading='';
 loading.role='status';
 loading.textContent='Loading the item…';
 recordDetails(item).replaceChildren(loading);
 const current=()=>view.openItem===item && view.openSession===session && recordDetails(item).contains(loading);
 try{
  while(current()){
   const version=item.dataset.listCardVersion,saveVersion=listSaveVersion;
   const detail=await readUntilLoaded(()=>requestListDetail(key,version,{copy:true}),current);
   if(!detail || !current()) return;
   if(detail.old){
    if(saveVersion!==listSaveVersion) continue;
    view.preserveRecordRowTop(()=>showOldDetail(item,view,detail));
    return;
   }
   if(item.dataset.listCardVersion!==version) continue;
   view.preserveRecordRowTop(()=>showLoadedDetail(item,view,detail,version));
  }
 }catch(error){
  if(!current()) return;
  loading.className='record-row-status';
  showActionFailure(loading,error.message);
  if(view===tableView){
   view.itemError(error.message);
   tableView.showHiddenActionResults();
  }
 }
}
// installListDetail starts the read of the current detail.
function showOldDetail(item,view,detail){
 const version=item.dataset.listCardVersion;
 view.presentItemRevision(item,version,renderListDetail(version,markOldDetail(detail),{view}),{initial:true});
}
const oldDetailReads=new WeakMap();
const typingPauseInDetail=pageTypingPause(
 JSON.parse(document.querySelector('[data-page-status]')?.dataset.statusOptions ?? '{}').typingQuietSeconds || 0);
async function replaceOldDetail(key,view,old){
 const session=view.openSession;
 if(oldDetailReads.get(old)===session) return;
 oldDetailReads.set(old,session);
 // A refresh of the table can move the old detail to a new row.
 const shown=()=>{
  const row=view.openItem;
  return row?.dataset.key===key && view.openSession===session && old.hasAttribute('data-old-detail') &&
   recordDetails(row).contains(old) ? row : null;
 };
 const inUse=row=>saving || unsavedItems().has(key) || listEditorOpen(row) || dateTimePickerOpen(recordDetails(row)) || sequenceFieldInUse(row);
 try{
  while(shown()){
   const version=shown().dataset.listCardVersion,saveVersion=listSaveVersion;
   const detail=await readUntilLoaded(()=>requestListDetail(key,version),shown);
   if(!detail) return;
   const unchanged=detail.revision && detail.revision===old.dataset.oldDetail;
   if(!unchanged){
    // A press can start during one of these waits. Its button stays until the save ends.
    do{
     await waitForStudioPointerHold();
     await typingPauseInDetail(shown);
     while(shown() && inUse(shown())) await new Promise(resolve=>setTimeout(resolve,200));
    }while(shown() && (studioPointerHold || document.feedbackPane));
   }
   const item=shown();
   if(!item) return;
   if(item.dataset.listCardVersion!==version || saveVersion!==listSaveVersion) continue;
   if(unchanged){
    delete old.dataset.oldDetail;
    view.retainLoadedDetail?.(version,detail.html);
    return;
   }
   const restoreFocus=recordDetails(item).contains(document.activeElement) ? restoreFocusAfterRefresh() : null;
   recordDetails(item).querySelector('[data-feedback-form]')?.retainDraft?.();
   view.preserveRecordRowTop(()=>showLoadedDetail(item,view,detail,version));
   restoreFocus?.();
  }
 }catch(error){
  // The item does not exist now, so its copy goes away.
  const item=shown();
  if(item){
   const status=document.createElement('p');
   status.dataset.listLoading='';status.role='status';status.className='record-row-status';
   showActionFailure(status,error.message);
   recordDetails(item).replaceChildren(status);
   if(view===tableView) view.itemError(error.message);
  }
 }finally{if(oldDetailReads.get(old)===session) oldDetailReads.delete(old);}
}
function replaceListDetail(detail,text,{retainSequence=true}={}){
 rememberSequence(detail);
 const sequence=retainSequence ? detail.querySelector('[data-sequence]') : null;
 const opened=openLinkedChanges(detail);
 detail.innerHTML=text;
 hidePendingPictureRows(detail);
 logFolds.restore(detail);
 restoreLinkedChanges(detail,opened);
 if(sequence && !detail.querySelector('[data-sequence]')) detail.querySelector('.list-item-fields')?.after(sequence);
}
function renderListDetail(revision,text,{retainLinks=false,view=tableView}={}){
 return (row,detail)=>{
  const links=retainLinks ? detail.querySelector('[data-list-review-links]') : null;
  row.dataset.detailRevision=revision;
  replaceListDetail(detail,text,{retainSequence:revision.startsWith('action:')});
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
  view.presentItemRevision(item,revision,renderListDetail(revision,text,{retainLinks:true,view}));
}
// Keep the default order for the return from Needs me. A refresh can change the unread ranks.
let beforeWaiting;
function waitingPriority(active,items){
''', WorkPreview(r''' if(closedRowsSelection){
  const plan=tableView.openItem;
  if(plan?.dataset.itemType==='plan' && plan.dataset.keptShow){
   const previous=closedRowsSelection.active;
   if(!tableView.opened.has(plan.dataset.key) || active.show!==previous.show || active.type!==previous.type ||
      active.owner!==previous.owner || active.query!==previous.query || active.filters.producer!==previous.filters.producer ||
      active.filters.tag!==previous.filters.tag) releaseFromShow(plan);
  }
 }
'''), r''' if(active.show!=='needs-me'){
  beforeWaiting=undefined;
  return;
 }
 if(!beforeWaiting) beforeWaiting=new Map(items.map(item=>[item.dataset.key,item.dataset.order]));
 else if(items.length===beforeWaiting.size && items.every(item=>beforeWaiting.has(item.dataset.key))){
  for(const item of items){
   const order=beforeWaiting.get(item.dataset.key);
   if(item.dataset.order!==order) item.dataset.order=order;
  }
 }
 const rank=item=>item.dataset.waitStart===undefined ? 2 : Number(Boolean(savedRow(item.dataset)));
 return (a,b)=>rank(a)-rank(b) || Number(a.dataset.waitStart ?? Infinity)-Number(b.dataset.waitStart ?? Infinity);
}
const waitsHeading=()=>content.querySelector('[data-waits-heading]');
let markedWaitRows=false;
/** Show the text in place of the buttons in the rows of the Needs me view. */
function markWaitRows(items){
 const any=waitingRows.any();
 if(!any && !markedWaitRows) return;
 markedWaitRows=any;
 for(const item of items){
  if(item.anchor || item.dataset.waitAsks===undefined) continue;
  for(const wait of item.querySelectorAll('[data-wait-cell]>.wait-item'))
   showSavedAnswer(wait,any ? waitingRows.find(item.dataset.key,wait.dataset.waitAsk) : undefined,
    line=>wait.querySelector('.stop-main').append(line));
 }
}
const stops=createStopsNow({section:content.querySelector('[data-stops-now]'),
 openItem:link=>{
  const key=new URLSearchParams(new URL(link.href).hash.slice(1)).get('item');
  if(!key) return;
  const ask=link.hasAttribute('data-list-ask') ? {link,question:link.closest('[data-action]').dataset.action} : undefined;
  void showListCard(key,link.textContent,{key,restore:()=>link.focus({preventScroll:true})},{readMissing:true,ask});
 },
 itemKey:key=>resolveListKey(content,key),
 itemRoot:()=>listOverlay,dialog:()=>reviewDialog,seconds:()=>content.dataset.refreshSeconds,
 // A Studio card host shows one item, so it reads no rows.
 enabled:!studioCardHost,
 savedGo:(key,result)=>{
  const row=rowIn(content,key) ?? pendingStudioRows.get(resolveListKey(content,key));
  if(!row) return;
  applyListReply(row,result);
  if(typeof result.item_marks==='string') row.dataset.marks=result.item_marks;
  if(typeof result.open_ask==='string') row.dataset.openAsk=result.open_ask;
 },
 /** Read the shown answers with a Go or a No. The new list then shows the saved state. */
 readShown:(data,listKey)=>{
  const key=resolveListKey(content,listKey);
  // The Go box can be newer than the List. Read only the update that the List row shows.
  // A row that is not loaded has no signed request, so its answers stay unread.
  const shown=shownRequest(key)?.request.match(/^[a-f0-9]{32}([a-f0-9]{64})/)?.[1];
  if(shown) data.set('seen_update',shown);
  else data.delete('seen_update');
  startListSave();
  const answer=startAnswerRead(data,key,answerRequest(key));
  return (result,saved)=>{
   answer.finish(result,saved);
   saving--;
   refreshAfterListSave(Boolean(result));
  };
 },
 // The rows of the section show the press in their own way.
 followGo:(key,send)=>followSend(key,send,()=>{}),
 changed:({held,questions})=>{
  stopQuestions=new Set(questions.map(key=>resolveListKey(content,key)));
  tableView.apply(false);
  window.frameElement?.dispatchEvent(new CustomEvent('for-you-snapshot',{bubbles:true,detail:{held}}));
 },
});
const tableView=createRecordTable({content:()=>content,
 pendingRows:()=>pendingStudioRows,orderRows:orderStudioRows,rowPriority:waitingPriority,rowControl:visibleRowControl,
 unsavedReasons,userClosed:discardShownEdits,
 sortValues:data=>{
  const values=Array.isArray(data.sortValues) ? data.sortValues : JSON.parse(data.sortValues);
  if(data.state==='Closed') values[6]=rowSearchValues(data)?.[1] ?? values[6];
  if(values.length===9){
   const rank=values[8];
   return [values[0],values[1],rank && {value:rank[0],secondary:rank[1]},...values.slice(2,8)];
  }
  return values;
 },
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
 focusFirstFilter:root=>{
  const owner=root.querySelector('#list-owner-type'),tag=root.querySelector('#list-tag-search');
  for(const input of [owner,tag]){
   input.value='';
   input.closeValueChoices();
  }
  owner.focusValuePicker();
 },
 // A pressed action sends the words with it, so its row can leave.
 // In Answered, words keep a row only while its answer is unread. Its draft stays saved.
 keepVisible:row=>!row.dataset.feedbackPending && row.dataset.undoPending!=='true' && row.dataset.sendHeld===undefined &&
  (!selectedShowIs('answered') || listRowChip(row.dataset)==='answered') &&
  itemHasWords(row.dataset.key,{unsentOnly:true}),
 closeHiddenItem:changingFilters=>!rowHasWords(tableView.openItem) && (changingFilters || !saving),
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
  if(!number || pendingStudioRows.has(key)) return '';
  if(!closedKeys.has(key)){
   if(!missingRows.has(key)){
    missingRows.set(key,'');
    queueMicrotask(()=>resolveMissingRow(key));
   }
   return missingRows.get(key);
  }
  return closedRowsFailed ? 'Item #'+number+' is closed' : '';
 },
 readTextSelection:query=>query || listSearchQuery ? selectedListText() : null,
 applied:(items,active,{rows,matches,count,textSelection})=>{
  closedRowsSelection={active,matches,count};
  loadRowSearch(active);
  const showRow=filterControl.row(content,'show');
  for(const row of rows){
   const chips=listFilterChips(row.dataset);
   const counted=listFilterMatch(row.dataset,chips,active.show);
   if((chips.length<2 && counted===chips[0]) || !matches(row,{...active,show:'all'})) continue;
   for(const button of filterControl.buttons(showRow)){
    const value=filterControl.value(button);
    const delta=Number(chips.includes(value))-Number(value===counted);
    if(delta) filterControl.setCount(button,Number(button.dataset.filterCount)+delta);
   }
  }
  const needsMe=filterControl.buttons(showRow).find(button=>filterControl.value(button)==='needs-me');
  const waiting=active.show==='needs-me';
  const table=studioTable(content);
  const wide=waiting ? items.filter(item=>!item.hidden && item.dataset.waitStart &&
   (item.anchor ?? item).parentNode===table) : [];
  const saved=wide.filter(item=>savedRow(item.dataset)),wideCount=wide.length-saved.length;
  markWaitRows(items);
  let byKey;
  const producerRow=filterControl.row(content,'producer'),typeRow=filterControl.row(content,'type');
  function addCount(row,value,change){
   for(const button of filterControl.buttons(row)){
    if(['all',value].includes(filterControl.value(button))) filterControl.setCount(button,Number(button.dataset.filterCount)+change);
   }
  }
  // Count one row in the Producer and Type chips, and tell if it passes both filters.
  function countRow(data,change){
   const producerMatches=!active.filters.producer || active.filters.producer===decodeURIComponent(data?.producer ?? '');
   const typeMatches=!active.type || active.type===data?.itemType;
   if(change && typeMatches) addCount(producerRow,data && staffChipPrefix+data.producer,change);
   if(change && producerMatches) addCount(typeRow,data?.itemType,change);
   return producerMatches && typeMatches;
  }
  if(waiting && waitingRows.any()){
   const wider={...active,show:'all',type:'',filters:{...active.filters,producer:''}};
   for(const row of rows)
    if(savedRow(row.dataset) && listFilterMatch(row.dataset,listFilterChips(row.dataset),'needs-me')==='needs-me' &&
       matches(row,wider)) countRow(row.dataset,-1);
  }
  const visibleStops=stops.show(waiting,(key,counted)=>{
   byKey ??= new Map(rows.map(row=>[row.dataset.key,row.dataset]));
   return countRow(byKey.get(resolveListKey(content,key)),Number(waiting && counted));
  });
  if(needsMe && visibleStops) filterControl.setCount(needsMe,Number(needsMe.dataset.filterCount)+visibleStops);
  waitsHeading().hidden=!waiting;
  stops.placeSaved(saved.length,saved.find(item=>!item.anchor)?.querySelector('[data-wait-cell]'),table?.closest('.list-table'));
  waitsHeading().toggleAttribute('data-none',!wideCount && Boolean(content.querySelector('[data-saved-answers]')));
  waitsHeading().querySelector('[data-waits-count]').textContent=String(wideCount);
  showQuestionChips(active.type);
  queueMicrotask(loadClosedRowsWhenShown);
  releaseClosedQuestionUpdate();
  showListTagSelection(active,[...rows,...closedPending],matches);
  drawOwnerFilter();
  drawTagFilter();
  selectUnseenDeliveries(rows,active,matches);
  mountTitleControls(tableView.openItem);
  mountOpenTagEditor(tableView.openItem);
  if(active.query || listSearchQuery){
   const changed=active.query!==listSearchQuery;
   listSearchQuery=active.query;
   searchRows=listSearchQuery ? items.filter(item=>!item.hidden) : [];
   updateSearchWindow(textSelection);
   if(changed){
    for(const copy of content.querySelectorAll('[data-record-motion]')) clearFuzzyMarks(copy);
    const org=document.querySelector('[data-org-view]');
    if(org) markOrgSearch(org,listHighlighter(textSelection));
   }
  }
  placeListNotices();
 },
 eligibleChip:(data,search,{filters,show})=>{
  if(closedHidden(data) || search && !matchesWords(data,search)) return;
  const tags=listTagSelection(filters.tag);
  if(tags.length){
   const itemTags=data.tags ? JSON.parse(data.tags) : [];
   if(!tags.every(tag=>itemTags.includes(tag))) return;
  }
  return listFilterMatch(data,listFilterChips(data),show);
 },
 filterFacets,
 counts:(items,count,{show,keys})=>{
  const now=stops.count(),waiting=show==='needs-me';
  const waits=items.filter(item=>listFilterChips(item.dataset).includes('needs-me')).length;
  const total=now+waits;
  const urgent=now ? ' · '+now+' stop work now' : '';
  if(waiting) return (total===1 ? '1 thing needs you' : total+' things need you')+urgent;
  const all=items.filter(item=>!closedHidden(item.dataset)).length+
   (keys.size ? 0 : closedPending.filter(entry=>!closedHidden(entry.dataset)).length);
  return count+' of '+all+' items shown · '+total+' need you'+urgent;
 },
});
function listOwnsFocus(){
 if(parent===window || document.hasFocus()) return true;
 const frame=window.frameElement;
 return frame!==null && frame.ownerDocument.activeElement===frame;
}
let pendingQuestionFocus=null;
function visibleRowControl(row,previous){
 const title=row.querySelector('[data-wait-title]');
 if(!title?.getClientRects().length) return row.querySelector('.list-toggle');
 if(previous?.hasAttribute('data-wait-answer')){
  const source=CSS.escape(previous.dataset.waitAnswer);
  return row.querySelector('[data-wait-answer="'+source+'"]') ?? title;
 }
 if(previous?.hasAttribute('data-wait-open')) return row.querySelector('[data-wait-open]') ?? title;
 return title;
}
function resumeQuestionFocus(){
 const pending=pendingQuestionFocus;
 if(!pending || pendingStudioRows.has(pending.key)) return;
 pendingQuestionFocus=null;
 if(document.activeElement!==pending.focus || !listOwnsFocus()) return;
 const row=rowIn(content,pending.key);
 if(row && !row.hidden) visibleRowControl(row)?.focus();
 else focusAfterQuestion(pending.source && rowIn(content,pending.source));
}
function focusAfterQuestion(item){
 pendingQuestionFocus=null;
 const rows=studioItems(),index=rows.indexOf(item);
 const candidates=index<0 ? rows : [...rows.slice(index+1),...rows.slice(0,index).reverse()];
 for(const row of candidates){
  if(row.hidden) continue;
  if(row.anchor){
   pendingQuestionFocus={key:row.dataset.key,source:item?.dataset.key,focus:document.activeElement};
   return;
  }
  const toggle=visibleRowControl(row);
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
 const rankWidth=table.querySelector('.list-rank-column')?.getBoundingClientRect().width ?? 0;
 const fixedWidth=['number','producer','eta'].reduce((sum,name)=>
  sum+table.querySelector('.list-'+name+'-column').getBoundingClientRect().width,rankWidth);
 const ownerWidth=Math.min(ownerName,(tableWidth-fixedWidth)*.25);
 const room=tableWidth-fixedWidth-ownerWidth;
 content.style.setProperty('--list-owner-width',ownerWidth+'px');
 content.style.setProperty('--list-state-width',room*(rankWidth ? .20 : .24)+'px');
 content.style.setProperty('--list-next-width',room*(rankWidth ? .29 : .36)+'px');
}
addEventListener('resize',sizeListColumns);
const seenDeliveries=new Set();
const pendingDeliveries=new Set();
const deliverySaveFailures=new Map();
let visibleUnseenDeliveries=[];
let savingDeliveredNews=false;
// The server adds the seen keys to each Studio response, so a seen save leaves the cached Studio page as it is.
let deliveredSeen=null,deliveryView=null;
function applyDeliveredSeen(keys){
 if(!keys) return;
 try{deliveredSeen=new Set(JSON.parse(keys));}catch(_){return;}
 if(deliveryView) selectUnseenDeliveries(...deliveryView);
}
function selectUnseenDeliveries(rows,active,matches){
 deliveryView=[rows,active,matches];
 const delivered={...active,show:'delivered'};
 visibleUnseenDeliveries=[];
 for(const row of rows){
  const key=row.dataset.deliveryKey;
  if(!key) continue;
  if(!deliveredSeen || deliveredSeen.has(key)) deliverySaveFailures.delete(key);
  else if(matches(row,delivered)) visibleUnseenDeliveries.push(key);
 }
 drawDeliveredMark();
}
function unseenDeliveryKeys(){
 return visibleUnseenDeliveries.filter(key=>!seenDeliveries.has(key) && !pendingDeliveries.has(key));
}
function drawDeliveredMark(){
 const button=content.querySelector('#filter-show-delivered');
 const mark=button?.querySelector('.new-mark');
 const keys=unseenDeliveryKeys();
 if(keys.length){
  if(mark) mark.hidden=false;
  else button?.append(content.querySelector('[data-studio-delivery-news]').content.cloneNode(true));
 }else if(mark && visibleUnseenDeliveries.some(key=>pendingDeliveries.has(key))){
  // Keep the icon inside its button until the filter handles the click.
  mark.hidden=true;
 }else mark?.remove();
 const notice=content.querySelector('#delivered-seen-failure');
 const failure=keys.find(key=>deliverySaveFailures.has(key));
 if(notice) showActionFailure(notice,deliverySaveFailures.get(failure) ?? '');
}
function applyPendingListSearch(){
 const search=content.querySelector('#list-search');
 search.dispatchEvent(new CustomEvent('filterchange',{bubbles:true,detail:filterControl.getWords(search)}));
}
async function markDeliveredSeen(){
 applyPendingListSearch();
 for(const key of unseenDeliveryKeys()) pendingDeliveries.add(key);
 drawDeliveredMark();
 if(savingDeliveredNews || !pendingDeliveries.size) return;
 savingDeliveredNews=true;
 while(pendingDeliveries.size){
  const keys=[...pendingDeliveries];
  try{
   const body=JSON.stringify({token:content.dataset.deliverySeenToken,keys});
   const response=await heldFetch(content.dataset.listPath+'?''' + DELIVERED_SEEN_QUERY + r'''',{
    method:'POST',headers:{'Content-Type':'application/json'},body,allowUndo:false,
    itemName:document.title,buttonName:'Delivered',requestTimeoutSeconds:listRequestSeconds(),
   });
   if(!response.ok) throw new Error((await response.json()).reason);
   for(const key of keys){
    seenDeliveries.add(key);
    deliverySaveFailures.delete(key);
   }
  }catch(error){
   for(const key of keys) deliverySaveFailures.set(key,error.message);
  }
  for(const key of keys) pendingDeliveries.delete(key);
  drawDeliveredMark();
 }
 savingDeliveredNews=false;
}
async function retryListRead(button,read){
 const notice=button.closest('p');
 if(notice.hidden) return;
 notice.hidden=true;
 let complete=false;
 try{complete=await read();}
 finally{
  // A successful read replaces the old notice.
  if(notice.isConnected && !complete) notice.hidden=false;
 }
}
function bindListControls(measureOwners=true){
 applyDeliveredSeen(content.getAttribute("''' + DELIVERED_SEEN_ATTRIBUTE + r'''"));
 for(const retry of content.querySelectorAll('[data-retry-list-read]'))
  retry.onclick=()=>void retryListRead(retry,()=>pageRefresh.refresh(true));
 content.querySelector('[data-retry-linked-read]')?.addEventListener('click',event=>void retryListRead(event.currentTarget,loadListCounts));
 bindFilterPickers();
 const delivered=content.querySelector('#filter-show-delivered');
 if(delivered) delivered.onclick=()=>void markDeliveredSeen();
 if(!measureOwners) return;
 const ownerNames=content.querySelectorAll('.list-owner-name');
 ownerNameWidth=0;
 if(ownerNames.length){
  const measure=document.createElement('canvas').getContext('2d');
  if(measure){
   measure.font=getComputedStyle(ownerNames[0]).font;
   const names=new Set(JSON.parse(content.dataset.ownerLabels || '[]'));
   for(const name of ownerNames) names.add(name.textContent);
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
function bindPictures(hold,selection){
 if(!selection) return;
 const post=hold.post;
 hold.post=(url,options,...args)=>post(url,{...options,onRequestId(id){
  options.onRequestId?.(id);
  window.stagePastedPictures(id,selection);
 }},...args);
}
function chooseScheduleScope(parent,{number,canEditFollowing,removing,parking,changingRule}){
 const dialog=scheduleControls.dialog('list-repeat-scope',parent);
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
 const words=panel.querySelector('[data-schedule-words]');
 const menu=form.querySelector('[data-later-menu]'),status=panel.querySelector('[data-schedule-status]');
 const picker=menu.querySelector('[data-later-custom]'),save=picker.querySelector('.later-save');
 let datePicker;
 trackParkMenu(menu,()=>{datePicker?.close();panel.remove();onParkClose?.();});
 const {start='',rule='',revision}=panel.dataset;
 const number=Number(panel.dataset.run || 0);
 const savedWords=words.value;
 const currentDraft=draft?.revision===revision && draft.number===number ? draft : undefined;
 until.value=currentDraft?.until ?? start;
 words.value=draft?.words ?? savedWords;
 let pickerUntil=until.value,editedUntil=currentDraft?.until;
 const draftUntil=()=>until.value===pickerUntil ? editedUntil : until.value;
 const startChanged=()=>!start || (draftUntil()!==undefined && start!==until.value);
 const recurrence=scheduleControls.bindRepeat(panel,until,()=>zone,edit,()=>datePicker.openCalendar(),startChanged);
 recurrence.restore(currentDraft?.repeat);
 words.addEventListener('input',()=>{
  datePicker.setCompact(Boolean(words.value.trim()));
  recurrence.update();edit();
  const summary=menu.querySelector('[data-later-summary]');
  summary.textContent=summary.textContent.replace(/^(Starts|Parks until) /,words.value.trim() ? 'Starts ' : 'Parks until ');
 });
 words.addEventListener('read-draft',()=>form.readDraft());
 until.addEventListener('input',event=>{
  if(event.detail?.edited!==false && until.value!==pickerUntil) editedUntil=until.value;
  pickerUntil=until.value;
  recurrence.update();
 });
 return {
  attach:control=>{
   datePicker=control;
   save.before(panel);
   control.setCompact(Boolean(words.value.trim()));
  },
  draft:()=>{
   const date=draftUntil();
   const changes={};
   if(date!==undefined && date!==start) changes.until=date;
   if(words.value!==savedWords) changes.words=words.value;
   if(recurrence.edited()) changes.repeat=recurrence.draft();
   if(Object.keys(changes).length) return {revision,number,...changes};
  },
  restore:draft=>{
   showWords(words,draft?.words ?? savedWords);
   const date=draft?.until;
   // Keep the date that an open picker shows when neither draft has a date.
   if(date!==undefined || draftUntil()!==undefined){until.value=pickerUntil=date ?? start;editedUntil=date;}
   recurrence.restore(draft?.repeat);
  },
  clearWords:()=>{words.value=savedWords;recurrence.update();},
  // The closed picker is not in the form, but its box still has the draft key.
  selectPictures:()=>window.selectPastedPictures?.(words),
  retainDate:()=>{pickerUntil=editedUntil=until.value;},
  data:(action)=>{
   const repeat=action==='schedule' ? recurrence.change() : undefined;
   return {number,revision,scope:'',repeat,words:words.value.trim(),startChanged:startChanged()};
  },
  applySeriesRepeat:data=>{
   if(data.scope==='this'){
    data.repeat=undefined;
    return true;
   }
   status.textContent=recurrence.error(data.repeat,data.startChanged);
   return !status.textContent;
  },
  scheduled:!!(start || rule),
  repeating:!!rule,
  words:()=>words.value.trim(),
  scope:(action,data)=>chooseScheduleScope(menu.hidden ? form : menu,
   {number,canEditFollowing:panel.hasAttribute('data-following'),removing:action==='remove',
    parking:action==='park' || action==='park-until-delivered',
    changingRule:action==='schedule' && recurrence.edited() && data.repeat!==undefined}),
  showError:message=>{status.textContent=message;},
 };
}
const boundAgentReplies=new WeakSet();
function bindAgentReply(form,item,view){
 if(boundAgentReplies.has(form)) return;
 boundAgentReplies.add(form);
 const key=item.dataset.key+'/'+form.dataset.agentReply;
 const field=form.elements.words,notice=form.querySelector('[role=alert]'),wait=form.querySelector('[data-save-wait]');
 // While an answer waits for its reply, its words cannot change and no second press is possible.
 const sync=()=>{
  const waiting=Boolean(agentDrafts.get(key)?.sending);
  field.readOnly=waiting;
  for(const button of form.querySelectorAll('button[value]'))
   button.disabled=waiting || (button.hasAttribute('data-needs-words') && !field.value.trim());
 };
 form.restoreReply=()=>{
  const draft=agentDrafts.get(key);
  field.value=draft?.words ?? '';
  // A copy that opens during the wait also says why it is closed.
  showActionFailure(wait,draft?.sending && draft.stored===false ? heldFetch.closedText : '');
  showActionFailure(notice,draft ? draft.error : tableView.actionNotice(item,form.dataset.agentReply));
  form.hidden=Boolean(draft?.sending && draft.stored);
  sync();
 };
 form.restoreReply();
 // The row and an open item window can both show this form.
 // The copy that nate types in keeps its cursor, because it does not change.
 const showDraft=typed=>{
  const shown=studioCopies(item.dataset.key).map(copy=>recordDetails(copy)
   .querySelector('[data-agent-reply="'+CSS.escape(form.dataset.agentReply)+'"]'));
  for(const copy of new Set([form,...shown])) if(copy!==typed) copy?.restoreReply?.();
 };
 field.addEventListener('input',()=>{
  sync();
  if(field.value) agentDrafts.set(key,{words:field.value});
  else {agentDrafts.delete(key);queueMicrotask(releaseDraftRows);}
  showDraft(form);
 });
 form.addEventListener('submit',async event=>{
  event.preventDefault();
  const button=event.submitter;
  if(!button || button.disabled || hiddenListControl(form) || agentDrafts.get(key)?.sending) return;
  if(button.hasAttribute('data-needs-words') && !field.value.trim()) return;
  const data=new URLSearchParams(new FormData(form));
  data.set('action',button.value);
  if(button.dataset.answer) data.set('answer',button.dataset.answer);
  const prior=agentDrafts.get(key);
  const answer=button.dataset.answer ?? button.value;
  const repeat=prior?.answer===answer && prior.words===field.value && prior.request;
  const request=repeat ? prior.request : freshListRequest(data.get('request'));
  if(repeat){
   data.set('token',prior.token);
   // The signed request of the first send names its replies.
   if(prior.changeRead) data.set('change_read',prior.changeRead);
   else data.delete('change_read');
  }
  data.set('request',request);
  const pending={words:field.value,answer,request,token:data.get('token'),changeRead:data.get('change_read'),sending:true};
  form.refused=false;
  agentDrafts.set(key,pending);
  showDraft();
  const requestState=view.startItemRequest(item.dataset.key);
  startListSave();
  const answerRead=readAnswer(item.dataset.key);
  let saved=false,refresh=false,restoreLink,reply;
  const questionKey=form.dataset.agentReply;
  const row=rowIn(content,item.dataset.key) ?? item;
  const submission=tableView.startAction(row,{questionKey});
  // The item stays in Questions to me while it has a question with no answer.
  const syncQuestion=()=>{
   const waits=waitsForAnswer(item);
   for(const copy of new Set([row,item])){
    copy.dataset.workQuestion=String(waits);
    if(!waits) releaseFromShow(copy);
   }
   if(!waits) restoreLink??=tableView.releaseLink(item.dataset.key);
   tableView.applyAction();
  };
  const showFailure=message=>{
   const label='Item '+item.dataset.number;
   tableView.showActionResult(row,submission,label,{kind:'failure',message,questionKey,hiddenMessage:label+': '+message});
  };
  const showUnsaved=isUnsaved=>{
   pending.unsaved=isUnsaved;
   syncQuestion();
   if(!isUnsaved) return;
   restoreLink?.();
   restoreLink=undefined;
  };
  const showStored=stored=>{
   pending.stored=stored;
   showDraft();
   if(!answersQuestion(pending)) return;
   syncQuestion();
   if(row.hidden) focusAfterAsk(item.dataset.key);
  };
  try{
   const {response,result}=await followSend(item.dataset.key,follow=>postListAction(data,{hasWords:Boolean(field.value.trim()),
    buttonName:button.getAttribute('aria-label') || button.textContent.trim(),
    onRequestId:id=>{follow(id);pending.requestId=id;},onStored:showStored}),showUnsaved);
   reply=result;
   refresh=response.ok;
   if(!response.ok || (result.applied===false && !result.words_saved)) throw new Error(result.reason || 'HTTP '+response.status);
   saved=true;
   // The server has the answer, so each copy leaves as after a stored save.
   pending.stored=true;
   if(pending.unsaved) showUnsaved(false);
   showDraft();
   if(agentDrafts.get(key)===pending) agentDrafts.delete(key);
   queueMicrotask(releaseDraftRows);
   const visible=recordDetails(item)?.querySelector('[data-agent-reply="'+form.dataset.agentReply+'"]');
   // The words are saved, so the box shows the reason of a refusal and does not offer the words again.
   if(result.applied===false) showFailure(result.reason);
   if(result.applied===false && button.value!=='question' && visible) visible.refused=true;
   if(result.applied===false || button.value==='question') showDraft();
   else visible?.closest('section').remove();
   if(!visible || !view.currentItemRequest(requestState)) return;
   const composer=recordDetails(item).querySelector('[data-feedback-form]');
   composer?.retainDraft?.();
   composer?.applySavedState?.(result,{hasDetail:Boolean(result.detail_html)});
   if(result.detail_html) installSavedListDetail(requestState,result.detail_revision,result.detail_html,{retainLinks:true},view);
   if(view===tableView && item.hidden && !rowHasWords(item)) view.closeCard(item.dataset.key);
   view.applyAction();
  }catch(error){
   if(saved){
    view.showActionResult(item,undefined,'Item '+item.dataset.number,
     {kind:'failure',message:'The answer was saved. Refresh the item to see the result.'});
    return;
   }
   pending.sending=false;
   pending.error=error.message;
   showDraft();
   const current=recordDetails(item)?.querySelector('[data-agent-reply="'+form.dataset.agentReply+'"]') ?? form;
   syncQuestion();
   restoreLink?.();
   // The row comes back first, so the reason shows on it.
   answerRead.end(false);
   showFailure(error.message);
   if(document.activeElement===document.body) current.elements.words.focus({preventScroll:true});
  }finally{
   delete pending.requestId;
   answerRead.end(saved,reply);
   saving--;
   refreshAfterListSave(refresh);
  }
 });
}
function bindFeedbackForm(form,view=tableView){
  let item=recordFromDetail(form);
  const key=item.dataset.key;
  drawWordsWait(key,form);
  const notice=form.querySelector('[data-send-status]');
  const unpark=form.querySelector('[value="unpark"]'),parkedDetail=form.querySelector('[data-parked-detail]');
  showActionFailure(notice,view.actionNotice(item));
  showListReadFailure(notice,linkedReviewDrafts.get(key));
  const waitingForm=form.hasAttribute('data-waiting-actions');
  const zone=content.dataset.zone;
  const confirmation=()=>({needsMe:item.dataset.needsMe,state:item.dataset.state,marks:item.dataset.marks,parked:item.dataset.parked,askedAfterPark:item.dataset.askedAfterPark,
   conversationChip:item.dataset.conversationChip,replyChip:item.dataset.replyChip,replyPill:item.dataset.replyPill,unread:item.dataset.unread==='true',
   unreadDelivery:item.dataset.unreadDelivery,unreadAnswer:item.dataset.unreadAnswer,
   unreadSort:JSON.parse(item.dataset.sortValues)[7]});
  let confirmed=confirmation();
  const syncConfirmed=(metadataOnly=false)=>{
   item.dataset.state=confirmed.state;
   item.dataset.needsMe=confirmed.needsMe;
   if(confirmed.marks!==undefined) item.dataset.marks=confirmed.marks;
   item.dataset.parked=confirmed.parked;
   if(confirmed.conversationChip!==undefined) item.dataset.conversationChip=confirmed.conversationChip;
   if(confirmed.replyChip!==undefined) item.dataset.replyChip=confirmed.replyChip;
   if(confirmed.replyPill!==undefined) item.dataset.replyPill=confirmed.replyPill;
   if(confirmed.askedAfterPark!==undefined) item.dataset.askedAfterPark=confirmed.askedAfterPark;
   item.dataset.unreadDelivery=confirmed.unreadDelivery;
   item.dataset.unreadAnswer=confirmed.unreadAnswer;
   if(!metadataOnly && unpark) unpark.hidden=confirmed.state!=='Scheduled' && (!isParked(confirmed) || confirmed.state==='Closed');
   const unpause=form.querySelector('[value="unpause"]');
   if(!metadataOnly && unpause) unpause.hidden=!itemMarks(item.dataset).includes('Paused');
   syncUnread(item,metadataOnly ? null : form,confirmed.unread,confirmed.unreadSort);
  };
  const applySavedState=(result,{keepDetailFocus=false,hasDetail=false,metadataOnly=false}={})=>{
   delete item.dataset.listReviewVersion;
  delete item.dataset.listReviewRead;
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
   if(typeof result.needs_me==='string') confirmed.needsMe=result.needs_me;
   if(confirmed.state==='Closed' || result.parked==='true'){
    releaseFromShow(item);
   }
   if(confirmed.state==='Closed'){
    closedKeys.add(key);
    if(!metadataOnly && !rowHasWords(item)) view.closeCard(key);
   }else delete item.dataset.closedReviewVersion;
   const unread=result.unread==='true';
   if(['true','false'].includes(result.parked))
    confirmed.parked=result.parked_until===deliveryParking ? deliveryParking : result.parked;
   if(['true','false'].includes(result.unread_delivery)) confirmed.unreadDelivery=result.unread_delivery;
   if(['true','false'].includes(result.unread_answer)) confirmed.unreadAnswer=result.unread_answer;
   if(['true','false'].includes(result.unread)){
    confirmed.unread=unread;
    confirmed.unreadSort=unread ? (result.unread_sort ?? confirmed.unreadSort) : 0;
   }
   if(typeof result.conversation_chip==='string') confirmed.conversationChip=result.conversation_chip;
   if(result.unpark_outcome && result.parked==='false'){
    confirmed.replyChip=item.dataset.unparkReplyChip;
    confirmed.replyPill=item.dataset.unparkReplyPill;
   }
   if(typeof result.reply_chip==='string') confirmed.replyChip=result.reply_chip;
   if(typeof result.reply_pill==='string') confirmed.replyPill=result.reply_pill;
   if(typeof result.unpark_needs_me==='string') item.dataset.unparkNeedsMe=result.unpark_needs_me;
   if(typeof result.unpark_reply_chip==='string') item.dataset.unparkReplyChip=result.unpark_reply_chip;
   if(typeof result.unpark_reply_pill==='string') item.dataset.unparkReplyPill=result.unpark_reply_pill;
   if(['true','false'].includes(result.open_ask)) item.dataset.openAsk=result.open_ask;
   if(['true','false'].includes(result.work_question))
    item.dataset.workQuestion=String(result.work_question==='true' && waitsForAnswer(item));
   if(['true','false'].includes(result.agent_question)) item.dataset.agentQuestion=result.agent_question;
   if(typeof result.late_reason==='string') item.dataset.lateReason=result.late_reason;
''', WorkPreview(r'''   if(typeof result.step==='string') item.dataset.step=result.step;
'''), r'''   syncConfirmed(metadataOnly);
   const stateCell=showListState(item,confirmed.state,confirmed.marks,result.state_time_html);
   if(typeof result.sequence_state_html==='string'){
    updateSequenceState(recordDetails(item),confirmed.state,result.sequence_state_html);
   }
''', WorkPreview(r'''   if(typeof result.plan_count==='string') showPlanCount(stateCell,result.plan_count);
'''), r'''   const lastPill=lastStateBadge(stateCell);
   const sortValues=JSON.parse(item.dataset.sortValues);
   let scheduledNote=item.querySelector('[data-scheduled-note]');
   if(typeof result.scheduled_note==='string'){
    if(!scheduledNote){scheduledNote=document.createElement('small');scheduledNote.dataset.scheduledNote='';lastPill.after(scheduledNote);}
    scheduledNote.textContent=result.scheduled_note;
   }else if(confirmed.state!=='Scheduled') scheduledNote?.remove();
   if(Array.isArray(result.eta_sort)){
    const eta=item.querySelector('.list-eta');
    eta.title=result.eta_full;
    eta.querySelector('.list-eta-full').textContent=result.eta_full;
    showEtaLines(eta.querySelector('.list-eta-text'),result.eta_short);
    eta.classList.toggle('warning',!result.scheduled_note && confirmed.state!=='Closed' &&
     result.eta_sort[0]===0 && result.eta_sort[1]*1000<Date.now());
    sortValues[3]=result.eta_sort;
   }
   if(typeof result.next_step_html==='string'){
    item.querySelector('[data-label="Next step"]').innerHTML=result.next_step_html;
    sortValues[6]=result.next_step_sort;
   }
   item.dataset.sortValues=JSON.stringify(sortValues);
   if(Array.isArray(result.eta_sort) && !prioritySaves.has(item.dataset.producer) && priorityBandNumber(priorityBand(item.dataset.producer))===item.dataset.number) showPriorityBand(item.dataset.producer,previewPriorityBand(item));
   if(typeof result.parked_until==='string'){
    let note=item.querySelector('[data-parked-note]');
    const text=result.parked_until ? 'Parked until '+result.parked_until : '';
    if(!metadataOnly && parkedDetail){
     parkedDetail.textContent=result.scheduled_note ?? text;
     parkedDetail.hidden=!parkedDetail.textContent;
    }
    if(result.parked_until){
     if(!note){note=document.createElement('small');note.dataset.parkedNote='';stateCell.append(note);}
     note.hidden=false;
     note.textContent=text;
    }else note?.remove();
   }
   if(['true','false'].includes(result.open_question)) item.dataset.openQuestion=result.open_question;
   if(['true','false'].includes(result.open_followup)) item.dataset.openFollowup=result.open_followup;
   if(['true','false'].includes(result.asked_after_park)) item.dataset.askedAfterPark=result.asked_after_park;
   const questionNote=item.querySelector('[data-open-question-note]');
   if(item.dataset.openQuestion==='true'){
    if(questionNote && typeof result.question_note_html==='string'){
     questionNote.outerHTML=result.question_note_html;
    }else if(!questionNote){
     const notes=stateCell.querySelectorAll('[data-list-waits]:not([hidden]),[data-new-answer],'
      +'[data-state-note]:not([hidden]),[data-list-state-time]');
     const anchor=Array.from(notes).at(-1) ?? lastPill;
     if(typeof result.question_note_html==='string') anchor.insertAdjacentHTML('afterend',result.question_note_html);
     else anchor.after(content.querySelector('[data-producer-answering-template]').content.cloneNode(true));
    }
   }else questionNote?.remove();
   // List 680: the note names who has the delivered Tell words, and since when.
   if(typeof result.words_note_html==='string'){
    const wordsNote=item.querySelector('[data-words-note]');
    if(wordsNote) wordsNote.outerHTML=result.words_note_html;
    else if(result.words_note_html){
     const notes=stateCell.querySelectorAll('[data-open-question-note],[data-list-waits]:not([hidden]),'
      +'[data-new-answer],[data-state-note]:not([hidden]),[data-list-state-time]');
     (Array.from(notes).at(-1) ?? lastPill).insertAdjacentHTML('afterend',result.words_note_html);
    }
   }
   if(typeof result.check_html==='string'){
    const check=item.querySelector('[data-list-check]');
    if(check) check.outerHTML=result.check_html;
    else if(result.check_html){
     const notes=stateCell.querySelectorAll('[data-open-question-note],[data-words-note],[data-list-waits]:not([hidden]),'
      +'[data-new-answer],[data-state-note]:not([hidden]),[data-list-state-time]');
     (Array.from(notes).at(-1) ?? lastPill).insertAdjacentHTML('afterend',result.check_html);
    }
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
      replaceListDetail(detail,result.waiting_details_html);
      installSequence(detail,view);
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
  const bugVerdicts=form.hasAttribute('data-bug-verdicts');
  // The box can show words that the server has not saved. They are not a draft, and no button sends them again.
  let unsaved,showsSentWords=false;
  const draftWords=()=>showsSentWords ? '' : words.value;
  const wordsToSend=()=>words.readOnly ? '' : words.value;
  const syncUnsavedWords=()=>{
   if(waitingForm || words.type!=='textarea') return;
   const latest=drafts.get(key),newer=Boolean(latest?.words?.trim());
   const shows=Boolean(unsaved?.words) && !newer;
   if(shows) showWords(words,unsaved.words);
   else if(showsSentWords) showWords(words,latest?.words ?? '');
   showsSentWords=shows;
   words.readOnly=shows || Boolean(unsaved && latest &&
    (unsaved.ids.includes(latest.requestId) || repairRequests.holds(key,latest)));
  };
  form.showUnsavedPresses=next=>{
   if(!next && !unsaved) return;
   unsaved=next;
   syncUnsavedWords();
   syncTell();
  };
  // No button sends an unsaved press a second time.
  const syncTell=()=>{
   for(const button of form.querySelectorAll('[data-unsaved-press]')){
    delete button.dataset.unsavedPress;
    button.disabled=Boolean(form.dataset.sending);
   }
   syncButtons();
   for(const button of unsaved ? form.querySelectorAll('button[name="action"],[data-later-toggle]') : []){
    if(button.disabled || !unsaved.actions.has(button.matches('[data-later-toggle]') ? 'park' : button.value)) continue;
    button.dataset.unsavedPress='';
    button.disabled=true;
   }
  };
  const syncButtons=()=>{
   const closed=closedKeys.has(key);
   // An old card has no note that the item is closed.
   if(closed && words.value.trim() && !recordDetails(item).querySelector('[data-closed-note]')){
    if(!notice.textContent) showActionFailure(notice,closedItemText);
   }else if(notice.textContent===closedItemText) showActionFailure(notice);
   if(view===tableView && studioQuestionReadNeedsUpdate(item)){
    const read=form.querySelector('[value="read"]');
    if(read) read.disabled=true;
   }
   const repaired=item.dataset.state==='Delivered';
   const retryRepair=repairRequests.get(key);
   const canReject=Boolean(!closed && notFixed && (bugVerdicts || repaired || retryRepair));
   if(repairActions) repairActions.hidden=!canReject;
   if(works){
    const hidden=!(bugVerdicts ? !closed : repaired) || Boolean(retryRepair);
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
    if(ask) ask.disabled=Boolean(form.dataset.sending) || !wordsToSend().trim();
    return;
   }
   const retry=matching('tell');
   const name=retry?.receiver ?? signed.receiver;
   const askRetry=matching('question','');
   const askReceiver=askRetry ? askRetry.askReceiver : signed.askReceiver;
   const split=signed.showAskName && askReceiver && askReceiver!==name;
   const wordsLabel=canReject && !bugVerdicts ? 'Your words about this repair' :
    split ? 'Your words' : 'Your words for '+name+' about this item';
   const tellLabel=retry?.tellLabel ?? signed.tellLabel;
   if(tell.textContent!==tellLabel) tell.textContent=tellLabel;
   tell.dataset.sendReceiver=name;
   words.placeholder=wordsLabel;
   words.setAttribute('aria-label',wordsLabel);
   tell.disabled=Boolean(form.dataset.sending) || !wordsToSend().trim();
   if(ask){
    const askLabel=ask.hasAttribute('data-followup') ? (split ? 'Ask a follow-up '+askReceiver : 'Ask a follow-up') :
     (split ? 'Ask '+askReceiver : 'Ask question');
    if(ask.textContent!==askLabel) ask.textContent=askLabel;
    if(askReceiver==null) ask.removeAttribute('data-send-receiver');
    else ask.dataset.sendReceiver=askReceiver;
    updateSendLabel(ask);
    ask.disabled=closed || tell.disabled;
   }
  };
  // Keep the signed update and recipient from the rendered form.
  const signed={request:form.elements.request.value,token:form.elements.token.value,receiver:sendReceiver(tell),
   changeRead:form.elements.change_read?.value,
   tellLabel:tell?.textContent,askReceiver:sendReceiver(ask),
   showAskName:form.hasAttribute('data-studio-question')};
  form.signedRequest={request:signed.request,token:signed.token,change_read:signed.changeRead ?? ''};
  // An item can open again from the same page text, so each new send has its own number, also the first one.
  const newRequest=()=>({...signed,request:freshListRequest(signed.request)});
  let fresh=newRequest();
  const draft=drafts.get(key);if(draft) showWords(words,draft.words);
  let draftStamp=draft?.stamp ?? 0;
  const unconfirmed=draft?.unconfirmed ?? new Set();
  const parkSettings=()=>JSON.parse(content.dataset.parking);
  const edit=()=>{
   words.removeAttribute('data-send-pending');
   draftStamp=Math.max(draftStamp,drafts.get(key)?.stamp ?? 0)+1;
   retain();persistDraft();
   showDraftInCopies(studioCopies(key),drafts.get(key),form);
   if(!words.value.trim()) queueMicrotask(releaseDraftRows);
  };
  const onParkClose=view===tableView ? undefined : refreshAfterOverlayPark;
  const scheduleEditor=form.querySelector('[data-schedule-template]')
   ? bindScheduleFields(form,until,zone,draft?.schedule,edit,onParkClose) : null;
  const matching=(action,scheduleKey)=>[...unconfirmed].findLast(attempt=>''', WorkPreview(r'''
   attempt.action==='approve-plan' ? action===attempt.action && scheduleKey===attempt.scheduleKey :
   '''), r'''attempt.words===draftWords() &&
   (attempt.action==='park-until-delivered' || attempt.until===until.value) &&
   (scheduleKey===undefined || attempt.scheduleKey===scheduleKey) &&
   (action===undefined || attempt.action===action));
  const identity=request=>{form.elements.request.value=request.request;form.elements.token.value=request.token;};
  async function saveTopDuringSend(){
   const request=newRequest(),data=new URLSearchParams(new FormData(form));
   data.set('action','top');data.set('words','');data.set('until','');data.delete('change_read');
   if(signed.changeRead) data.set('change_read',signed.changeRead);
   data.set('request',request.request);data.set('token',request.token);
   startListSave();
   const answer=readAnswer(key);
   const priority=beginPrioritySave(item,'top');
   let saved=false,reply;
   try{
    const {response,result}=await postListAction(data,{buttonName:'Top'});
    reply=result;
    if(result.applied===false) return;
    if(!response.ok || result.state!=='saved') throw new Error(result.reason || 'The server has not confirmed the priority save.');
    saved=result.applied!==false;
    if(saved) priority.confirm(result);
   }catch(error){
    showActionFailure(notice,error.message);
   }finally{
    answer.end(saved,reply);
    priority.finish(saved);saving--;
    refreshAfterListSave(true);
   }
  }
  const retainDraft=()=>{
   const latest=drafts.get(key);
   if(latest?.stamp>draftStamp) return;
   const schedule=waitingForm ? latest?.schedule : scheduleEditor?.draft();
   if(schedule && schedule.words===latest?.schedule?.words) schedule.requestId=latest?.schedule?.requestId;
   drafts.set(key,{error:latest?.stamp===draftStamp ? latest.error : undefined,scheduleError:latest?.scheduleError,
    words:waitingForm ? latest?.words ?? '' : draftWords(),stamp:draftStamp,unconfirmed,schedule,
    requestId:latest?.stamp===draftStamp ? latest.requestId : undefined});
   identity(matching() ?? fresh);
  };
  const retain=()=>{retainDraft();syncTell();};
  form.retainDraft=retainDraft;
  // A refusal can return words to the draft while the form is not on the page.
  form.readDraft=()=>{const latest=drafts.get(key);if(latest) form.restoreWords(latest);};
  form.restoreWords=latest=>{
   drawWordsWait(key,form);
   draftStamp=latest.stamp;
   showWords(words,latest.words);
   syncUnsavedWords();
   scheduleEditor?.restore(latest.schedule);
   // An edit in one copy keeps the reason of the last refusal in the other copy.
   if(latest.error) showActionFailure(notice,latest.error);
   syncTell();
  };
  if(draft?.error) showActionFailure(notice,draft.error);
  bindActionWordsRetries(item,view);
  form.syncRepair=syncTell;
  form.applySavedState=applySavedState;
  if(clearsAwaitingSnapshot.has(key)) setCardSubmitting(form,true);
  else if(closedKeys.has(key) && !itemHasWords(key) && item.dataset.replyChip!=='answered') setClosedFormButtons(form);
  syncPriorityButton(item,form);
  retain();
  form.showUnsavedPresses(waitingRows.unsaved(key));
  const persistDraft=()=>{
   try{repairRequests.rememberDraft(key,drafts.get(key));}
   catch(error){showActionFailure(notice,error.message);}
  };
  form.clearSentWords=(stamp,sent)=>{
   // The server removes outer spaces from the words that it sends.
   // A send from the other box can take the picture out of this box first. The buttons follow this box also then.
   if(words.value.trim()===sent?.trim() && (stamp===undefined || draftStamp===stamp)) showWords(words,'');
   syncTell();
  };
  const clearSentDraftFields=(stamp,sent)=>{
   form.clearSentWords(stamp,sent);
   for(const row of studioCopies(key,item,view.openItem,tableView.openItem)){
    const current=recordDetails(row).querySelector('[data-feedback-form]');
    if(current!==form) current?.clearSentWords?.(stamp,sent);
    drawItemDraft(row);
   }
  };
  const clearSavedDraft=(stamp,sent)=>{
   const latest=drafts.get(key);
   if(latest?.words!==sent || (stamp!==undefined && latest.stamp!==stamp)) return;
   drafts.set(key,{...latest,words:''});
   clearSentDraftFields(stamp,sent);
   queueMicrotask(releaseDraftRows);
   persistDraft();
  };
  function sendDraftWords(sent,schedule=false){
   const latest=drafts.get(key);
   if(!latest?.error || latest.stamp!==draftStamp || Boolean(latest.scheduleError)!==schedule || !sent?.trim()) return;
   for(const copy of studioCopies(key)){
    const status=recordDetails(copy).querySelector('[data-feedback-form] [data-send-status]');
    if(status?.textContent===latest.error) showActionFailure(status);
   }
   delete latest.error;
   delete latest.scheduleError;
   tableView.showHiddenActionResults();
  }
  form.captureWords=()=>{
   retainDraft();
   const stamp=draftStamp,sent=wordsToSend();
   let requestId;
   const returned=()=>{
    const latest=drafts.get(key);
    if(requestId && latest?.requestId===requestId) delete latest.requestId;
   };
   return {words:sent,returned,
    // A reload follows the sent words. It does not show them as unsent.
    sending:id=>{
     const latest=drafts.get(key);
     if(!sent.trim() || latest?.stamp!==stamp || latest.words!==sent) return;
     sendDraftWords(sent);
     requestId=id;
     latest.requestId=id;
    },
    clear:()=>{returned();clearSavedDraft(stamp,sent);}};
  };
  words.addEventListener('input',edit);until.addEventListener('input',edit);
  words.addEventListener('read-draft',form.readDraft);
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
  const submit=async submitter=>{
   const formKey=form.elements.keeper.value+'/'+form.elements.id.value;
   const current=recordFromDetail(form);
   const buttonAction=submitter?.value || 'tell';
   const makesWorkItem=buttonAction==='turn-into' || buttonAction.startsWith(''' + json.dumps(WORK_ITEM_ACTION_PREFIX) + r''');
   const closedRead=buttonAction==='read' && current?.dataset.replyChip==='answered';
   const sendsDraft=hasText(drafts.get(key)) && (buttonAction==='tell' || buttonAction==='park' ||
    buttonAction==='park-until-delivered' || submitter?.dataset.laterPreset);
   if(closedKeys.has(key) && !closedRead && !makesWorkItem && !sendsDraft){
    if(!cardSubmitBlocked(form,view.rowFading(key)) && !closingListForms.has(form)) showActionFailure(notice,closedItemText);
    return;
   }
   if(clearsAwaitingSnapshot.has(key) ||
    !view.canSubmit(form,formKey) || current!==view.openItem || !form.isConnected || view.rowFading(key)) return;
   if(buttonAction==='top' || buttonAction==='clear-top'){
    if(submitter.disabled || closingListForms.has(form) || prioritySaves.has(current.dataset.producer)) return;
    if(buttonAction==='top' && form.dataset.sending){void saveTopDuringSend();return;}
   }
   if(cardSubmitBlocked(form)) return;
   if(item!==current){item=current;confirmed=confirmation();}
   const parkForDelivery=buttonAction==='park-until-delivered',preset=Boolean(submitter?.dataset.laterPreset);
   const parks=buttonAction==='park' || parkForDelivery || preset;
   const action=buttonAction==='park' && scheduleEditor?.words() ? 'schedule'
    : buttonAction==='unpark' && scheduleEditor?.scheduled ? 'unschedule' : preset ? 'park' : buttonAction;
   const questionRead=action==='read' && current.dataset.questionItem!==undefined;
   const closesItem=action==='remove' ||
    (questionRead && current.dataset.questionItem===questionFromNate && current.dataset.state==='Answered');
   const saveAttempt=questionRead ? newSaveAttempt() : '';
   if(questionRead && view===tableView && studioQuestionReadNeedsUpdate(current)) return;
   if(action==='question' && view===tableView && studioQuestionUpdateIsPending(current)){
    if(!words.value.trim()) return;
    showStudioQuestionUpdate(current);
    const nextForm=recordDetails(current).querySelector('[data-feedback-form]:has(button[value="question"]:enabled)');
    if(nextForm===form || !nextForm?.submitFollowupAfterUpdate?.()){
     view.showActionResult(current,undefined,'Item '+current.dataset.number,{kind:'failure',
      message:'Studio could not send the follow-up. Your draft is still available.'});
    }
    return;
   }
   const scheduleWrite=['schedule','unschedule','start-now'].includes(action);
   const parkingReceipt=parks || scheduleWrite;
   const changesParking=parks || action==='unpark' || scheduleWrite;
   const closeSavedCard=()=>view.closeCard(key,{focusShow:parkForDelivery});
   const focusUnpark=buttonAction==='unpark' && document.activeElement===unpark;
   const rejectsRepair=action==='not works';
   const usesWords=action==='tell' || action==='question' || rejectsRepair;
   const saveAction=changesParking || action==='read' || action==='remove' || action==='works';
   const readReceiver=questionRead && wordsToSend().trim() ? form.dataset.readReceiver : null;
   const receiver=readReceiver ?? sendReceiver(submitter ?? tell);
   const heldSave=saveAction && content.dataset.undoEnabled==='true';
   const asksQuestion=action==='question';
   if(rejectsRepair && repairRequests.sending(key)) return;
   let typedTell=false;
   const submittedWords=rejectsRepair ? normalizeRepairWords(wordsToSend()) : wordsToSend().trim();
   if((action==='tell' || asksQuestion) && !submittedWords) return;
   if(action==='tell'){
    const pending=[...(unresolvedActionWords.get(key)?.values() ?? [])].find(record=>
     record.typedTell && (record.data.get('words') ?? record.preview?.words)?.trim()===submittedWords);
    if(pending){
     if(pending.sending){
      bindActionWordsRetries(item,view);
      // The send already runs, so this press sends no action with the read.
      void saveAnswerRead(key,answerRequest(key,item),readAnswer(key));
     }
     else await checkActionWords(item,view.startAction(item),pending.data,{...pending,view,retry:true});
     return;
    }
   }
   if(parkForDelivery && scheduleEditor?.words()){
    scheduleEditor.showError('Clear the instruction to park until delivery.');return;
   }
   const schedule=scheduleEditor?.data(action);
   if(scheduleEditor?.repeating && (changesParking || action==='remove')){
    schedule.scope=action==='start-now' ? 'this' : await scheduleEditor.scope(action,schedule);
    if(!schedule.scope || closedKeys.has(key) && !sendsDraft || !view.canSubmit(form,formKey) || !form.isConnected) return;
   }
   const pictures=window.selectPastedPictures?.(action==='schedule' ? form.querySelector('[data-schedule-words]') : words);
   if(action==='schedule' && !scheduleEditor.applySeriesRepeat(schedule)) return;
   const scopedRemove=action==='remove' && Boolean(schedule?.scope);
   const workAction=['work-on-now','add-to-queue','choose-mockup'].includes(action);
   const choice=submitter?.dataset.target ?? submitter?.dataset.choice ?? '';
   const scheduleKey=''', WorkPreview(r'''action==='approve-plan' ? submitter.dataset.revision+choice :
    '''), r'''scheduleWrite || schedule?.scope ? JSON.stringify(schedule) : choice;
   const clearsPriority=action==='clear-top';
   const changesPriority=clearsPriority || action==='top';
   const retry=changesPriority || (preset && !parkForDelivery) ? undefined : matching(action,scheduleKey);
   let parkingTime=parkForDelivery ? deliveryParking : retry?.parkingTime ?? until.value;
   if(action==='schedule' && !schedule.startChanged) parkingTime='';
   else if(action==='park' && !parkForDelivery && !retry && (preset || !/^\d{4}-\d{2}-\d{2}$/.test(parkingTime))){
    parkingTime=parkRequestTime(form,submitter,zone,parkSettings(),until.value);
    if(!parkingTime){showActionFailure(notice,'Choose a future parking time.');return;}
   }else if(action==='schedule'){
    if(!retry && (action==='schedule' || !/^\d{4}-\d{2}-\d{2}$/.test(parkingTime))){
     const at=dateTimeDraftEpoch(zone,parkingTime,true);
     if(!(at>Date.now())){showActionFailure(notice,'Choose a future start time.');return;}
     parkingTime=new Date(at).toISOString();
    }
   }
   if(changesParking) closeDateTimePicker(form.querySelector('[data-later-menu]'),false);
   const attempt=retry ?? {...fresh,action,words:wordsToSend(),until:until.value,parkingTime,scheduleKey};
   identity(attempt);
   const data=new URLSearchParams(new FormData(form));data.set('action',parkForDelivery ? 'park' : action);
   if(words.readOnly) data.set('words','');
   if(workAction) data.set('words',choice);
   if(action==='turn-into'){data.set('target',choice);data.set('words','');}
   const makesTask=action==='work-item-task' || action==='turn-into' && choice==='Task';
   if(makesTask) data.set('assignee_id',submitter.closest('[data-task-assignment]').dataset.assignee);
   else data.delete('assignee_id');
   if(attempt.changeRead) data.set('change_read',attempt.changeRead);
   else data.delete('change_read');
   if(parks || scheduleWrite) data.set('until',parks ? parkingTime : '');
   if(action==='schedule' || clearsPriority) data.set('words','');
   if(schedule?.scope){data.set('scope',schedule.scope);data.set('run',schedule.number);}
   if(scheduleWrite || schedule?.scope) data.set('schedule_revision',schedule.revision);
   if(action==='schedule'){
    data.set('schedule_words',schedule.words);
    if(schedule.repeat!==undefined) data.set('repeat',schedule.repeat);
   }
''', WorkPreview(r'''   if(action==='approve-plan'){
    data.set('revision',submitter.dataset.revision);
    data.set('words',choice);
    data.set('until','');
   }
'''), r'''   if(action==='schedule') sendDraftWords(schedule.words,true);
   else if(!workAction''', WorkPreview(" && action!=='approve-plan'"), r''') sendDraftWords(data.get('words'));
   let repair;
   if(rejectsRepair){
    data.set('words',submittedWords);
    retainDraft();
    repair=repairRequests.begin(key,data,receiver,drafts.get(key));
   }
   if(!retry){
     if(!changesPriority && !rejectsRepair && (!preset || parkForDelivery)) unconfirmed.add(attempt);
    fresh=newRequest();
   }
   if(action==='park' || (action==='schedule' && schedule.startChanged)) scheduleEditor?.retainDate();
   // These actions end the instruction without its pictures. Take the pictures at the press, so no upload changes the draft during the save.
   const endedPictures=action!=='schedule' && (scheduleWrite || schedule?.scope) ? scheduleEditor?.selectPictures()?.() : undefined;
   retainDraft();
   const bugWorks=bugVerdicts && action==='works';
   const carriesActionWords=(bugWorks || ['read','park','unpark','unpause','unschedule','top'].includes(action)) &&
    data.get('words').trim();
   const priorityWithWords=action==='top' && Boolean(carriesActionWords);
   const prioritySend=priorityWithWords && rememberPriorityWords(data,true);
   const stampAtSubmit=draftStamp;
   let submittedRequestId;
   const clearConfirmedDraft=()=>{
    const clearSchedule=scheduleWrite || Boolean(schedule?.scope);
    const remove=action==='remove' || bugWorks;
    if(!clearSchedule && !remove) return;
    unconfirmed.delete(attempt);
    const latest=drafts.get(key);
    if(draftStamp!==stampAtSubmit || latest?.stamp!==stampAtSubmit) return;
    const clearWords=remove && latest.words===attempt.words && words.value===attempt.words;
    if(clearWords) words.value='';
    drafts.set(key,{...latest,words:clearWords ? '' : latest.words,
     schedule:clearSchedule ? undefined : latest.schedule});
    // The form can stay on the page or get the path of a picture, so it shows the draft without the sent fields.
    form.restoreWords(drafts.get(key));
    showDraftInCopies(studioCopies(key),drafts.get(key),form);
    if(clearWords) persistDraft();
   };
   startListSave();
   if(asksQuestion){
    // The item closes at the press. Its row shows the result of the save.
    const row=view===tableView ? item : rowIn(content,key);
    view.closeCard(key);
    if(row){
     if(row!==item){item=row;confirmed=confirmation();}
     if(view!==tableView){view=tableView;view.closeCard(key);}
    }
   }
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
''', WorkPreview(r'''   let planReleased=false,planReads=0;
   const pendingPlan=async result=>{
    if(!result.plan_pending){
     // The server answers this read at once, so wait before the next one. A short pass ends before the second read.
     if(planReads++) await new Promise(resolve=>setTimeout(resolve,1000));
     return false;
    }
    if(!planReleased){
     planReleased=true;
     answer.end(true);
     saving--;
     pageRefresh.changed();
     refreshAfterListSave(true);
    }
    return true;
   };
'''), r'''   if(clearsPriority) clearsAwaitingSnapshot.add(key);
   let priority=null;
   const hadFocus=asksQuestion && recordDetails(item).contains(document.activeElement);
   const focus=submitter===document.activeElement ? submitter : null;
   let focusChoice;
   const trackFocus=event=>{if(event.target!==document.body) focusChoice=event.target;};
   if(hadFocus) document.addEventListener('focusin',trackFocus);
   let saved=false,applied=false,notApplied=false,refused=false,retried=false,stale=false,focusParkedAfterClose=false,focusDraft=false,nextForm,reply;
   let keptByFilter=false;
   let removeConfirmedClosed=false;
   let refreshQuestionUpdate=false,linkedAnswerChanged=false;
   let refreshRefusal=false;
   let refreshListToken=false;
   let repairDelivered=false,pendingRepairDelivery;
   const clearsUnread=action==='read' || usesWords && (!asksQuestion || item.dataset.questionItem===undefined);
   const unreadBefore=item.dataset.unread,wasVisible=!item.hidden;
   const unparking=action==='unpark';
   const releasesLink=action==='read' || parks || scheduleWrite || rejectsRepair || action==='remove';
   // The List shows the same item behind the item window.
   const listed=view===tableView ? null : rowIn(content,key),listRow=listed ?? item;
   const parkedNote=item.querySelector('[data-parked-note]');
   const removing=action==='remove' && schedule?.scope!=='this';
   const parking=parks && action!=='schedule';
   let restoreLink;
   const previewUnpark=()=>{
    // Keep the row in the selected Show filter until fresh rows arrive.
    keepInShow(listRow);
    unpark.hidden=true;
    if(parkedDetail) parkedDetail.hidden=true;
    if(parkedNote) parkedNote.hidden=true;
    item.dataset.parked='false';
    item.dataset.needsMe=item.dataset.unparkNeedsMe;
    item.dataset.replyChip=item.dataset.unparkReplyChip;
    item.dataset.replyPill=item.dataset.unparkReplyPill;
    showListState(item,item.dataset.state);
   };
   const restoreParking=(metadataOnly=false)=>{
    releaseFromShow(listRow);
    if(parkedNote) parkedNote.hidden=false;
    if(parkedDetail) parkedDetail.hidden=!parkedDetail.textContent;
    syncConfirmed(metadataOnly);
    showListState(item,confirmed.state,confirmed.marks);
   };
''', WorkPreview(r'''
   const chips=action==='choose-mockup' ? form.querySelectorAll('.mockup-setting button') : [];
   for(const chip of chips) chip.setAttribute('aria-pressed',String(chip===submitter));
'''), r'''   // Show the state after the press. A press that came back shows it again when its save continues.
   const showPress=()=>{
    if(removing){
     item.dataset.state='Closed';
     item.dataset.replyChip='closed';
     if(!heldSave){
      item.dataset.replyPill='closed';
      showListState(item,'Closed');
     }
     unpark.hidden=true;
     syncUnread(item,form,false,0);
    }
    if(parking){
     item.dataset.parked=parkForDelivery ? deliveryParking : 'true';
     item.dataset.askedAfterPark='false';
     item.dataset.replyChip='parked';
     if(!heldSave){
      item.dataset.replyPill='parked';
      showListState(item,item.dataset.state);
     }
    }
    if(unparking) previewUnpark();
    if(clearsUnread) item.dataset.unread='false';
    if(heldSave && !unparking) item.dataset.undoPending='true';
    if(releasesLink) restoreLink=view.releaseLink(key);
   };
   const startSubmission=()=>{
    ''', WorkPreview(r'''if(action!=='approve-plan') '''), r'''setCardSubmitting(form,true,asksQuestion ? form : recordDetails(item));
    if(closesItem) closingListForms.add(form);
    else if(changesPriority) priority=beginPrioritySave(item,action);
    else syncPriorityButton(item,form);
    showActionFailure(notice);
    showPress();
    return view.startAction(item,{redraw:!changesPriority});
   };
   const keepChoiceDraft=action==='tell' && recordDetails(item).querySelector('.list-ask [name="answer"]');
   const staysInPlace=keepChoiceDraft || (action==='tell' || asksQuestion) &&
    (sendKeepsRow(item) || workQuestionKeepsRow(item) || !asksQuestion && studioQuestionKeepsRow(item));
   // The item stays for a different open question and for words that this save does not send.
   const hasMore=!saveAction && !usesWords && (workQuestionKeepsRow(item) || studioQuestionKeepsRow(item) ||
    !carriesActionWords && itemHasWords(key,{unsentOnly:true}));
   // A mockup choice changes only its button.
   const changesPlace=!staysInPlace && !rejectsRepair && !unparking && !changesPriority && !hasMore''', WorkPreview(r''' &&
    action!=='approve-plan' && !chips.length'''), r''';
   // Without Undo, a row of the List shows the new state of Park, Close and Mark read.
   const leaves=changesPlace && (!saveAction || scheduleWrite || action==='works');
   const submission=changesPriority ? startSubmission() : view.preserveRecordRowTop(startSubmission);
   const answer=readAnswer(key);
   // A question closes its item. Without a row, the reason of a failed save shows above the rows.
   const resultView=asksQuestion ? tableView : view;
   const showUnsaved=(message,undone,shownSubmission)=>{
    const label='Item '+item.dataset.number;
    // The reason stays above the rows when a different item is open.
    const result={kind:undone ? 'undone' : 'failure',message,hiddenMessage:undone ? undefined : label+': '+message};
    resultView.showActionResult(item,shownSubmission,label,result);
    if(listed && resultView!==tableView) tableView.showActionResult(listed,undefined,label,result);
   };
''', WorkPreview(r'''   if(action==='approve-plan'){
    if(view===tableView) keepInShow(item);
    startRunningPlan(notice,submitter.textContent);
   }
   showRunningPlan(form);
'''), r'''   const showAnswering=()=>{
    // Keep the row in the selected Show filter until the save result arrives.
    keepInShow(listRow);
    const data=item.dataset,question=data.questionItem!==undefined || data.itemType===questionType;
    if(data.state==='Closed' ? asksQuestion && question : asksQuestion || !isParked(data)){
     if(isParked(data)) data.askedAfterPark='true';
     data.replyChip='answering';
     data.replyPill=question || !itemMarks(data).some(mark=>mark!=='New answer') ? 'answering' : '';
     showListState(item,asksQuestion && question && ['Answered','Closed'].includes(data.state) ? 'Working' : data.state);
    }
    view.applyAction();
   };
   const restoreAnswering=()=>{
    releaseFromShow(listRow);
    syncConfirmed(stale);
    showListState(item,confirmed.state,confirmed.marks);
    view.applyAction();
   };
   let stateBeforeRepair;
   const showRepair=()=>{
    // Change a Delivered row to Working at the press.
    if(item.dataset.state==='Delivered'){stateBeforeRepair=item.dataset.state;showListState(item,'Working');}
    view.applyAction();
   };
   const undoAction=()=>{
    if(asksQuestion){
     stops.askEnded(key,false);
     if(staysInPlace) restoreAnswering();
     else view.applyAction();
     return ()=>{
      stops.ask(key);
      if(staysInPlace) showAnswering();
     };
    }
    if(staysInPlace){restoreAnswering();return showAnswering;}
    if(rejectsRepair){
     if(stateBeforeRepair!==undefined) showListState(item,stateBeforeRepair);
     view.applyAction();
     return showRepair;
    }
    if(!saveAction || !latestRequest()) return;
    delete item.dataset.undoPending;
    if(unparking) restoreParking();
    else{
     syncConfirmed();
     if(!heldSave) showListState(item,confirmed.state,confirmed.marks);
    }
    restoreLink?.();
    view.applyAction();
    return ()=>{
     if(!latestRequest()) return;
     showPress();
     if(unparking) view.applyAction();
    };
   };
   const takeBack=()=>{
    answer.undo();
    const repeatAction=undoAction();
    return ()=>{answer.repeat();repeatAction?.();};
   };
   // This action does not hide an earlier press that is not saved.
   const keepUnsavedShown=()=>{
    if(waitingRows.unsaved(key)) queueMicrotask(()=>showUnsavedSend(true));
   };
   const listedHold=listed && holdCard(listed,()=>tableView.applyAction());
   const hold=holdCard(item,hidden=>{
    if(hidden){
     view.applyAction();
     if(leaves) listedHold?.hide();
     keepUnsavedShown();
    }else if(!saved) listedHold?.restore();
   },{hideDuringUndo:!unparking && !rejectsRepair && !staysInPlace,
    undoPressed:()=>endUnsaved ? undefined : takeBack()});
   if(action==='schedule' || action==='remove' || usesWords || carriesActionWords) bindPictures(hold,pictures);
   if(asksQuestion){
    stops.ask(key);
    if(staysInPlace) showAnswering();
    else hold.hide();
    focusAfterAsk(key);
   }
   let hidUnread=false,showsTask=false,previewed=false;
   const previewSave=stored=>{
    if(!stored) return;
    previewed=true;
    if(rejectsRepair) showRepair();
    else if(staysInPlace){
     if(!keepChoiceDraft) hold.preview(words);
     showAnswering();
    }else if(leaves || changesPlace && view!==tableView) hold.hide();
    else if(makesTask){
     showsTask=true;
     item.dataset.replyPill='';
     item.dataset.unreadAnswer='false';
     showListState(item,'Working');
     view.applyAction();
    }
    hidUnread=clearsUnread && wasVisible && item.hidden;
    keepUnsavedShown();
   };
   // Bring the item back while the server has not saved the press, and take it away again after that.
   let endUnsaved;
   const showUnsavedSend=isUnsaved=>{
    if(saved) return;
    if(isUnsaved) hold.restore();
    if(isUnsaved===Boolean(endUnsaved)) return;
    if(isUnsaved){
     endUnsaved=takeBack();
    }else{
     endUnsaved();
     endUnsaved=undefined;
     previewSave(previewed);
    }
   };
   followHold(key,hold,showUnsavedSend,true);
   const showUnparkResult=result=>{
    // The fading Undo message alone confirms a held, cleared Unpark.
    const undoConfirms=heldSave && result.unpark_outcome==='cleared';
    const message=undoConfirms ? '' : unparkMessages[result.unpark_outcome] ?? 'Unpark result unavailable';
    const label='Item #'+item.dataset.number;
    const hiddenMessage=undoConfirms ? undefined : result.unpark_outcome==='cleared' ? label+' unparked.' : label+': '+message+'.';
    view.showActionResult(item,submission,label,{kind:'success',message,hiddenMessage});
   };
   const showRepairDelivery=(row,resultView,result,delivered)=>{
    const message=delivered ? '' :
     result.delivery_pending ? 'Saved. Delivery is pending.' :
     !result.not_fixed_receipt ? 'Saved. Delivery status is unavailable.' :
     result.send_failure || 'Saved. The sender has not confirmed delivery.';
    const label='Item #'+(row ?? item).dataset.number;
    const hiddenMessage=delivered ? undefined : label+': '+message;
    if(row) resultView.showActionResult(row,submission,label,{kind:'success',message,hiddenMessage});
   };
   const showSavedActionResult=result=>{
    if(action==='unpark'){
     showUnparkResult(result);
    }else if(rejectsRepair){
     showRepairDelivery(item,view,result,repairDelivered);
    }else if(action==='tell' && !stale && !typedTell){
     view.showActionResult(item,submission,'Item #'+item.dataset.number,{kind:'success',message:''});
    }else view.applyAction();
   };
   const followRepairDelivery=async pending=>{
    function currentCard(){
     const card=activeListCard()?.item?.dataset.key===key ? activeListCard() : null;
     return {row:card?.item ?? rowIn(content,key),resultView:card?.view ?? tableView};
    }
    const sync=()=>recordDetails(currentCard().row)?.querySelector('[data-feedback-form]')?.syncRepair?.();
    sync();
    const outcome=await pending.catch(error=>({error:error.message}));
    const result=outcome.result ?? {not_fixed_receipt:{state:'accepted'},
     send_failure:'Saved. '+(outcome.error || 'Delivery status is unavailable.')};
    if(outcome.clearDraft) clearSentDraftFields(repair.payload.stamp,repair.payload.words);
    sync();
    const {row,resultView}=currentCard();
    if(latestRequest()) showRepairDelivery(row,resultView,result,outcome.delivered);
   };
   const reportReadFailure=error=>{
    const body=new URLSearchParams({row:key,keeper:data.get('keeper'),id:data.get('id'),
     request:data.get('request'),token:data.get('token'),feedback:data.get('words'),
     failure_attempt:saveAttempt,reason:error.message});
    const edit={draft:{feedback:data.get('words')}};
    if(latestRequest()){
     const draft={edit,failureAttempt:saveAttempt,message:'',listRead:true,request,
      settle(result){
       if(!latestRequest()) return;
       const card=activeListCard()?.item?.dataset.key===key ? activeListCard() : null;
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
         draft.message=result.reason || '';
         const message=draft.message;
         showResult({kind:'failure',message,hiddenMessage:label+': '+message});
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
    linkedReviewSaveReports.add(saveAttempt,{body,edit,outcomeUnknown:true});
   };
   const post=async()=>{
    if(repair){
     const outcome=await repairRequests.send(key,actionPath,hold,repair.resume,previewSave);
     if(outcome.refusal){refused=true;throw new Error(outcome.refusal);}
     if(outcome.error) throw new Error(outcome.error);
     // The normal end of a save starts from the state after the press. A refusal keeps the item back.
     endUnsaved?.();
     repairDelivered=outcome.delivered;
     pendingRepairDelivery=outcome.delivery;
     saved=true;
     stale=!currentRequest();
     if(outcome.clearDraft) clearSentDraftFields(repair.payload.stamp,repair.payload.words);
     if(!latestRequest()) return;
     return outcome.result;
    }
    const tellOrAsk=action==='tell' || asksQuestion;
    const options={method:'POST',body:data,onRequestId:id=>{
     const draft=drafts.get(key);
     if(draft?.stamp!==stampAtSubmit) return;
     submittedRequestId=id;
     if(action==='schedule' && draft.schedule) draft.schedule.requestId=id;
     else if(data.get('words') && data.get('words')===draft.words) draft.requestId=id;
    }};
    if(saveAttempt) options.headers={[reviewSaveAttemptHeader]:saveAttempt};
    const requestTimeoutSeconds=listRequestSeconds();
    let endWait;
    const onStored=stored=>{
     if(!stored && tellOrAsk && hasTypedWords(data.get('words'))) endWait=startWordsWait(key,form);
     previewSave(stored);
    };
    const hasWords=Boolean(action==='schedule' ? schedule.words.trim() : !workAction && data.get('words')?.trim());
''', WorkPreview(r'''    if(action==='approve-plan') options.onPending=pendingPlan;
'''), r'''    const response=await hold.post(actionPath,{...options,requestTimeoutSeconds,group:'item/'+key,onStored,
     itemName:listItemName(key),buttonName:submitter?.getAttribute('aria-label') || submitter?.textContent.trim() || action,
     hasWords,
     allowUndo:Boolean(action==='works' || usesWords || heldSave)},saveAction || asksQuestion ? null : receiver).finally(()=>endWait?.());
    if(response.ok) endUnsaved?.();
    applied=response.ok;
    if(!questionRead){
     refused=!priorityWithWords && !(clearsPriority && retried) && !response.ok && (response.status<500 ||
      (!carriesActionWords && !asksQuestion && !parkingReceipt && !clearsPriority && action!=='remove'));
     if(!changesPriority && !parkingReceipt) saved=response.ok;
    }
    const result=await response.json().catch(error=>{
     if(questionRead) throw new Error(reviewUnreadableSave);
     throw error;
    });
    const holdRefused=response.headers?.get('X-Send-Hold')==='refused';
    if(holdRefused) refused=true;
    // Without proof, the server possibly saved the press.
    if(listHoldMissing(response,result) || result?.reason===reviewUnconfirmedSave) refused=false;
    if(questionRead && response.status===404 && result?.hold_state===reviewHeldUndone) throw new SendUndone();
    if(questionRead) refused=holdRefused || (!response.ok && response.status<500 &&
     !listHoldMissing(response,result) && !result?.failure_attempt);
    if(response.ok && result?.applied===false){
     // The item keeps these words with the reason that the action was not applied.
     saved=true;applied=false;
     if(questionRead && latestRequest()) linkedReviewDrafts.delete(key);
     if(priorityWithWords){
      forgetPriorityWords(key,data.get('request'));
      bindActionWordsRetries(item,view);
     }
     // Some actions send no typed words. Those words stay in the form.
     if(action==='schedule'){
      if(drafts.get(key)?.stamp===stampAtSubmit) scheduleEditor.clearWords();
     }else if(!workAction && data.get('words').trim()) clearSavedDraft(stampAtSubmit,attempt.words);
     return result;
    }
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
       result.reason===''' + json.dumps(the_list.QUESTION_CHANGED_REFUSAL) + r''' ||
       result.reason===''' + json.dumps(the_list.NEW_ANSWER_REFUSAL) + r''');
     throw new Error(result.reason || 'HTTP '+response.status);
    }
    typedTell=action==='tell' && result?.words_receipt===true;
    // After the receipt, the server keeps the words and offers a failed delivery again.
    if(saved && !typedTell && (usesWords || questionRead) || carriesActionWords && result?.words_receipt===true)
     clearSavedDraft(stampAtSubmit,attempt.words);
    stale=!currentRequest();
    if(!latestRequest()){
     // A later action does not hide the reason of a failed save.
     if(!response.ok) throw new Error(result?.reason || 'HTTP '+response.status);
     return;
    }
    delete item.dataset.undoPending;
    if(priorityWithWords){
     const matches=result?.priority_request===data.get('request');
     refused=holdRefused || (response.status===400 && Boolean(result?.reason)) ||
      (response.status===409 && matches && result.priority_outcome==='not_saved');
     if(refused){
      forgetPriorityWords(key,data.get('request'));
      bindActionWordsRetries(item,view);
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
   // Without the receipt, the reply also carries the detail of a Closed item.
   const readSavedItem=async({receipt=true}={})=>{
    const query=new URLSearchParams({'item-state':data.get('id'),keeper:data.get('keeper')});
    if(receipt) query.set('park-request',attempt.request);
    try{
     const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
     if(response.ok) return await response.json();
    }catch(_){}
   };
   try{
    let result;
    try{result=await post();}
    catch(error){
     // The server ended an unproved press, so a second post has a new press ID.
     if((!parkingReceipt && !clearsPriority) || refused || error instanceof SendUndone || error.message===reviewUnconfirmedSave) throw error;
     if(parkingReceipt) await new Promise(resolve=>setTimeout(resolve,Number(content.dataset.parkRetrySeconds)*1000));
     applied=false;
     // After a later action, this action is not sent again. Its reason shows.
     if(!latestRequest()) throw error;
     retried=true;
     result=await post();
    }
    reply=result;
    const showOlderResult=()=>{if(result?.applied===false && result.reason) showUnsaved(result.reason);};
    if(result?.applied===false){notApplied=true;answer.end(false);}
    if(!latestRequest()){showOlderResult();return;}
    saved=true;
    if(notApplied){
     delete item.dataset.undoPending;
     const current=await readSavedItem({receipt:false});
     if(!latestRequest()){showOlderResult();return;}
     stale=!currentRequest();
     clearConfirmedDraft();
     hold.restore();
     view.preserveRecordRowTop(()=>{
      if(staysInPlace) restoreAnswering();
      if(unparking) restoreParking(stale);
      if(current) applySavedState(current,{metadataOnly:true});
      else{syncConfirmed(stale);showListState(item,confirmed.state,confirmed.marks);}
      removeConfirmedClosed=action==='remove' && confirmed.state==='Closed';
      if(confirmed.state!=='Closed') restoreLink?.();
      if(current && !stale) presentListDetail(item,current,view);
      view.applyAction();
      // The open item shows the reason in its note.
      const label='Item '+item.dataset.number;
      const notice={kind:'success',message:'',reason:result.reason,hiddenMessage:result.reason ? label+': '+result.reason : undefined};
      view.showActionResult(item,submission,label,notice);
      if(listed) tableView.showActionResult(listed,undefined,label,notice);
     });
     return;
    }
    if(makesWorkItem){
     closedKeys.delete(key);
     item.removeAttribute('data-closed-row');
     if(result.task_assignment){
      const assigned=result.task_assignment;
      item.dataset.owner=assigned.owner;
      item.dataset.ownerName=assigned.owner_name;
      item.dataset.producer=assigned.producer;
      if(assigned.producer===data.get('keeper')) item.dataset.keeperProduces='true';
      else delete item.dataset.keeperProduces;
      item.querySelector('[data-label="Owner"]').innerHTML=assigned.owner_html;
      item.querySelector('[data-label="Producer"]').innerHTML=assigned.producer_html;
      const sort=JSON.parse(item.dataset.sortValues);
      sort[1]=assigned.owner_sort;
      sort[2]=assigned.producer_sort;
      item.dataset.sortValues=JSON.stringify(sort);
     }
     delete item.dataset.questionItem;
     if(typeof result.item_type==='string'){
      item.dataset.itemType=result.item_type;
      item.querySelector('[data-label="Item"] [data-item-type]').outerHTML=result.type_icon_html;
      updateListTags(item,result.tags,listOwnsFocus());
      showListTitle(key,result.title,result.title_sort);
     }
    }
    if(action==='remove' && result.detail_unavailable){
     const current=await readSavedItem();
     if(!latestRequest()) return;
     stale=!currentRequest();
     if(current?.item_state==='Closed') result={...result,...current,detail_unavailable:false};
    }
    removeConfirmedClosed=action==='remove' && result?.item_state==='Closed';
    if(clearsPriority) return;
    priority?.confirm(result);
    if(staysInPlace) releaseFromShow(listRow);
    // A kept reply has no receipt, so the check reads it.
    if(result.words_receipt || carriesActionWords && result.kept){
     void checkActionWords(item,submission,data,{check:result.delivery,typedTell,view});
    }else if(result.send_failure && carriesActionWords){
     hold.restore();
     applySavedState(result,{metadataOnly:true});
     showActionFailure(notice,result.send_failure);
     retainDraft();persistDraft();
     return;
    }
    clearStudioQuestionUpdate(item);
    const reopened=stale && view.openItem?.dataset.key===key;
    if(!reopened || !removeConfirmedClosed) clearConfirmedDraft();
    if(stale && !(questionRead && result.detail_closed)){
     if(reopened && !removeConfirmedClosed) return;
     hold.restore();
     view.preserveRecordRowTop(()=>{
      const currentForm=reopened && recordDetails(view.openItem)?.querySelector('[data-feedback-form]');
      (currentForm?.applySavedState ?? applySavedState)(result,{metadataOnly:!reopened});
      // The item closed at the press. Its next opening shows the saved question.
      if(asksQuestion && !reopened) presentListDetail(item,result,view);
      showSavedActionResult(result);
     });
     return;
    }
    const closes=parks || scheduleWrite || action==='remove' || result.detail_closed;
    if(closes){
     hold.restore();
     view.preserveRecordRowTop(()=>{
      if((scheduleWrite || schedule?.scope || result.detail_closed) && result.detail_html && result.detail_revision)
       presentListDetail(item,result,view);
      nextForm=applySavedState(result,{keepDetailFocus:changesParking,hasDetail:true,metadataOnly:stale});
      if(!stale) closeSavedCard();
      view.applyAction();
      if(result.detail_unavailable)
       view.showActionResult(item,submission,'Item '+item.dataset.number,
        {kind:'failure',message:'Saved; the item could not refresh.'});
     });
     return;
    }
    if(!rejectsRepair) view.startDeliveryWindow(request,result);
    let revision=result.detail_revision,text=result.detail_html ?? result.waiting_details_html;
    if(typeof text!=='string' && ('delivery_pending' in result || revision || result.detail_unavailable)){
     revision='action:'+attempt;
     text=await readListDetail(key,revision);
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
      installSavedListDetail(request,revision,text,undefined,view);
     }
     showSavedActionResult(result);
     const show=item.dataset.keptShow;
     keptByFilter=unparking && show!==undefined && show===item.dataset.keptMatch &&
      show===closedRowsSelection?.active.show && !listFilterChips(item.dataset).includes(show);
     if(wasVisible && !rowHasWords(item) && (item.hidden || keptByFilter) && view.opened.has(key)){
      const focus=document.activeElement;
      const inside=recordDetails(item).contains(focus);
      focusParkedAfterClose=focusUnpark && (inside || focus===document.body);
      view.closeCard(key);view.applyAction();
      if(hadFocus && listOwnsFocus() && (inside || focus===document.body)) focusAfterQuestion(item);
     }
    });
   }catch(error){
    stale=!currentRequest();
    if(!saved) answer.end(false);
    refreshListToken=refused && error.message===listTokenRefusal;
    // An undone send saved nothing, so the item returns to its state before Send and keeps the words.
    const undone=error instanceof SendUndone;
    const unknownRead=questionRead && !saved && !refused && !undone;
    const showOlderFailure=()=>{
     // The later action owns the state of the row.
     hold.restore();
     showUnsaved(error.message,undone);
    };
    if(!latestRequest()){
     if(unknownRead) reportReadFailure(error);
     else if(!saved) showOlderFailure();
     return;
    }
    delete item.dataset.undoPending;
    if(carriesActionWords && !undone && !refused && (!questionRead || saved) && (!parkingReceipt || saved))
     void checkActionWords(item,submission,data,{unknown:true});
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
       view.showActionResult(item,submission,'Item '+item.dataset.number,
        {kind:'failure',message:'Saved; the item could not refresh.'});
      }else view.savedItemError(request);
     });
     return;
    }
''', WorkPreview(r'''
    if(action==='top' && priority?.starts){
     const current=await readSavedItem();
     if(!latestRequest()){showOlderFailure();return;}
     stale=!currentRequest();
     if(current?.item_state==='Working'){
      priority.started=true;
      applySavedState(current,{metadataOnly:true});
      // An unconfirmed save has no proof of a failure, so its own text stays.
      if(error.message!==reviewUnconfirmedSave && !error.message.includes('The top priority save failed.'))
       error.message='The item is ''' + working_label + r'''. The top priority save failed. '+error.message;
     }
    }
'''), r'''    const wasHidden=item.hidden;
    let current;
    if((!refused || retried) && (parkingReceipt || action==='remove')){
     current=await readSavedItem();
     stale=!currentRequest();
     if(!latestRequest()){
      if(!(action==='remove' ? current?.remove_request_saved : current?.park_request_saved)) showOlderFailure();
      return;
     }
     // A failed read back after a retry does not show that the server refused the park.
     if(retried && !current) refused=false;
    }
    if(carriesActionWords && parkingReceipt && !undone && !refused)
     void checkActionWords(item,submission,data,{unknown:current?.park_request_saved!==true});
    hold.restore();
    view.preserveRecordRowTop(()=>{
     if((staysInPlace || showsTask) && !saved) restoreAnswering();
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
        saved=applied=true;
        const reopened=stale && view.openItem?.dataset.key===key;
        if(action!=='remove' || (receipt===true && !reopened)) clearConfirmedDraft();
       }
       if(!stale) presentListDetail(item,current,view);
       if((!stale && confirmedByReadback) || removeConfirmedClosed) closeSavedCard();
       if(confirmedByReadback) view.applyAction();
      }else{
       syncConfirmed(stale);
       if(!heldSave && (removing || parking)) showListState(item,confirmed.state,confirmed.marks);
       restore=confirmed.state!=='Closed';
      }
     }else if(unparking){
      restoreParking(stale);
     }else if(clearsUnread) item.dataset.unread=unreadBefore;
     if(restore) restoreLink?.();
     if(!confirmedByReadback){
      refreshRefusal=refused && !undone;
      if(!stale && !asksQuestion && (refused || hidUnread) && !view.opened.size) view.openCard(key);
      const refusedWords=data.get('words') || data.get('schedule_words');
      if(!refreshQuestionUpdate || linkedAnswerChanged || refusedWords?.trim() ||
       error.message===''' + json.dumps(the_list.QUESTION_CHANGED_REFUSAL) + r'''){
       const prefix=repairRequests.get(key)?.accepted && rejectsRepair && !refused ? 'Delivery not confirmed: ' : '';
       if(!unknownRead){
        const reason=refused ? unsentListWords(error.message,refusedWords) : error.message;
        showUnsaved(undone ? error.message : prefix+reason,undone,submission);
       }
      }
     }
     // The return animation uses the confirmed sort keys.
     if(!saved && refused && wasHidden && !item.hidden) view.applyAction();
    });
    if(unknownRead) reportReadFailure(error);
   }
   finally{
    if(prioritySend) prioritySend.sending=false;
    answer.end(saved && !notApplied,reply);
    if(hold.restore() || listed) view.applyAction();
    listedHold?.restore();
    if(asksQuestion) void stops.askEnded(key,saved && !notApplied);
    const submitted=drafts.get(key);
    const target=action==='schedule' ? submitted?.schedule : submitted;
    if(submittedRequestId && submitted?.stamp===stampAtSubmit && target?.requestId===submittedRequestId){
     if(!saved) saveOutbox.refusalShown(submittedRequestId);
     // A reload must still follow a Tell that waits for its delivery.
     if(!saved || !typedTell) delete target.requestId;
    }
    if(!rejectsRepair && (saved || refused)) unconfirmed.delete(attempt);
    if(!applied) endedPictures?.restore();
    view.preserveRecordRowTop(()=>{
     closingListForms.delete(form);
     if(latestRequest() && removeConfirmedClosed) clearItemPriorityDisplay(item,data.get('keeper'));
''', WorkPreview(r'''
     if(action==='approve-plan') form.querySelector('[data-plan-running]')?.remove();
     if(!saved || notApplied) for(const chip of chips) chip.setAttribute('aria-pressed',String(chip!==submitter));
'''), r'''     priority?.finish(saved && !notApplied);
     if(listed && priority) view.applyAction();
     if(!clearsAwaitingSnapshot.has(key)){
      const closed=closedKeys.has(key) && item.dataset.replyChip!=='answered';
      const active=view.openItem?.dataset.key===key ? view.openItem : item;
      const controls=stale && !closed ? form : (recordDetails(active) ?? form);
      if(closed && !hasText(drafts.get(key))) setClosedFormButtons(form,controls);
      else setCardSubmitting(form,false,controls);
''', WorkPreview(r'''      showRunningPlan(controls);
'''), r'''      syncPriorityButton(active,controls.querySelector('[data-feedback-form]') ?? form);
      (controls.querySelector('[data-feedback-form]') ?? form).syncRepair?.();
     }
     if(!stale) retainDraft();
     if(nextForm && !stale){
      bindFeedbackForm(nextForm,view);
      if(currentRequest()) drawItemDraft(item);
     }
    });
    if(!stale && focusUnpark && listOwnsFocus() &&
       (focusParkedAfterClose || document.activeElement===document.body || document.activeElement===unpark)){
     const currentUnpark=recordDetails(item).querySelector('[value="unpark"]:not([hidden])');
     const focusFilter=saved && (item.hidden || keptByFilter);
     const target=focusFilter ? content.querySelector('[data-filter-row="show"] [aria-pressed="true"]')
      : currentUnpark ?? item.querySelector('.list-toggle');
     if(target?.getClientRects().length){
      target.focus({preventScroll:true});
      if(focusFilter){
       const status=content.querySelector('[data-hidden-action-status]');
       const top=target.getBoundingClientRect().top;
       const inset=stuckPageActionsBottom()+12;
       if(top<inset || status.getBoundingClientRect().bottom>innerHeight)
        scrollBy({top:Math.floor(top-inset),behavior:'instant'});
      }
     }
    }
    if(!stale && !saved && parks){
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
    ''', WorkPreview(r'''if(planReleased){
     listSaveVersion++;
     pageRefresh.abandon();
     refreshNeeded=true;
    }else '''), r'''saving--;pageRefresh.changed();
    if(hadFocus || (notApplied && focus)){
     document.removeEventListener('focusin',trackFocus);
     if(!stale && listOwnsFocus()){
      if(item.hidden && (!focusChoice || recordDetails(item).contains(focusChoice))) focusAfterQuestion(item);
      else if(!item.hidden && (!focusChoice?.isConnected || focusChoice===submitter) &&
       (document.activeElement===document.body || document.activeElement===submitter)){
       const again=notApplied ? recordDetails(item).querySelector('[data-feedback-form] button[value="'+CSS.escape(action)+'"]') : submitter;
       const target=(!saved || notApplied) && again?.matches(':enabled') ? again : item.querySelector('.list-toggle');
       target.focus({preventScroll:true});
      }
     }
    }
    if(refreshRefusal && view!==tableView && currentRequest()) await refreshRefusedListOverlay(item,view,{focus});
    // After an older action with no confirmed save, the refresh shows the saved state of the row.
    refreshAfterListSave(!saved && !latestRequest() || latestRequest() && (notApplied || refreshListToken || refreshQuestionUpdate || linkedAnswerChanged || refreshRefusal && view!==tableView || changesPriority || action==='remove' || stale || Boolean(view.deliveryRequest()) ||
      (saved && (listed || changesParking || item.dataset.waitingForAnswer!=='true')) ||
      (!saved && (refused && asksQuestion || !refused && (parkingReceipt || action==='remove')))));
   }
  };
  form.submitFollowupAfterUpdate=()=>{
   if(!ask || ask.disabled) return false;
   form.requestSubmit(ask);
   return true;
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
function retainPriorityWords(data,sending=false){
 const key=data.get('keeper')+'/'+data.get('id'),identity=data.get('request');
 readingSavedWords.get(key)?.add(identity);
 const records=unresolvedActionWords.get(key) ?? new Map();
 const record={data,path:actionPath,priority:true,sending};
 records.set(identity,record);
 unresolvedActionWords.set(key,records);
 return {name:priorityWordsStorage+key+'/'+identity,record};
}
function rememberPriorityWords(data,sending=false){
 const {name,record}=retainPriorityWords(data,sending);
 try{sessionStorage.setItem(name,data.toString());}catch(_){}
 return record;
}
function forgetPriorityWords(key,identity){
 const records=unresolvedActionWords.get(key);
 records?.delete(identity);
 if(!records?.size) unresolvedActionWords.delete(key);
 try{sessionStorage.removeItem(priorityWordsStorage+key+'/'+identity);}catch(_){}
}
function restorePriorityWords(){
 try{
  for(const name of Object.keys(sessionStorage)){
   if(!name.startsWith(priorityWordsStorage)) continue;
   const data=new URLSearchParams(sessionStorage.getItem(name));
   if(data.get('action')==='top' && data.has('keeper') && data.has('id') &&
      data.has('request') && data.has('token')) retainPriorityWords(data);
  }
 }catch(_){}
}
restorePriorityWords();
// The words of a Go stay in the browser until the server has them or the words field shows them.
const goWordsStorage='studio-go-words/';
// Each ask, answer and text has its own record, so other words never replace these words.
const goWordsId=data=>[data.get('ask'),data.get('answer') ?? '',data.get('words')?.trim() ?? ''].join('\n');
const goWordsName=data=>goWordsStorage+data.get('keeper')+'/'+data.get('id')+'/'+goWordsId(data);
function keepGoWords(data){
 if(!data.get('words')?.trim()) return;
 try{localStorage.setItem(goWordsName(data),data.toString());}catch(_){}
}
function forgetGoWords(data){
 try{localStorage.removeItem(goWordsName(data));}catch(_){}
}
function restoreGoWords(){
 try{
  for(const name of Object.keys(localStorage)){
   if(!name.startsWith(goWordsStorage)) continue;
   const data=new URLSearchParams(localStorage.getItem(name));
   if(goWordsName(data)!==name || !data.get('token') || !data.get('words')?.trim()) continue;
   const key=resolveListKey(content,data.get('keeper')+'/'+data.get('id')),records=unresolvedActionWords.get(key) ?? new Map();
   records.set(goWordsId(data),{data,path:goPath,go:true});
   unresolvedActionWords.set(key,records);
  }
 }catch(_){}
}
restoreGoWords();
function dropGoWords(item,id,record,key=item.dataset.key){
 const records=unresolvedActionWords.get(key);
 forgetGoWords(record.data);
 if(records?.get(id)===record) records.delete(id);
 if(!records?.size) unresolvedActionWords.delete(key);
 answerNotice(item,'',true,record.data.get('ask'),true);
}
// The server does not have these words. The page keeps them until the words field shows them.
function unsentGoWords(item,data,refused){
 if(!data.get('words')?.trim()) return;
 const key=item.dataset.key,records=unresolvedActionWords.get(key) ?? new Map();
 records.set(goWordsId(data),{data,path:goPath,go:true,unsaved:true,refused});
 unresolvedActionWords.set(key,records);
 bindOpenActionWordsRetries(key);
}
function openWordsDetail(key){
 // Only the card body of an open item has this button. A body from before the item opened again does not count.
 return [rowIn(content,key),tableView.openItem,activeListCard()?.item].filter(item=>item?.dataset.key===key)
  .map(recordDetails).find(detail=>detail?.querySelector('[data-edit-description]'));
}
function cardWithoutField(key){
 const detail=openWordsDetail(key);
 return Boolean(detail) && !detail.querySelector('[data-feedback-form] textarea[name="words"]');
}
// A closed item has no words field. An item that waits for an answer can also have none.
// The server says if the item is closed and if it has a words field, because the page can have no row of it, or an old card.
function noWordsField(item,record){
 return record.closed || !record.wordsField && cardWithoutField(item.dataset.key);
}
// Unsent words show the word "Picture" in place of their image lines.
function wordsWithoutImages(words){
 const line=new RegExp(''' + json.dumps(pasted_image.LINE_PATTERN) + r''');
 const lines=words.split('\n'),kept=lines.filter(text=>!line.test(text));
 return kept.length===lines.length ? words : [...kept,'Picture'].join('\n').trim();
}
// Without a row or a words field on the shown card, the notice shows all unsent words of the ask.
function unsentGoNotice(item,record,reason){
 const {key,questionItem}=item.dataset,ask=record.data.get('ask');
 const waits=!openWordsDetail(key) && (!item.isConnected || questionItem!==undefined && questionItem!==questionFromNate);
 const words=!record.closed && !cardWithoutField(key) && !waits ? [] : [...(unresolvedActionWords.get(key)?.values() ?? [])]
  .filter(other=>other===record || other.go && other.data.get('ask')===ask && (other.unsaved || other.lost==='unsent'))
  .map(other=>'“'+wordsWithoutImages(other.data.get('words').trim())+'”');
 record.reason=reason;
 answerNotice(item,'Not sent: '+reason+(words.length ? ' You wrote: '+words.join(' and ') : ''),true,ask,true);
}
// An empty words field gets the unsent words back. Their notice then keeps only the reason. A newer notice stays.
function returnGoWords(item,records,field){
 if(!field) return;
 for(const [id,record] of [...(records ?? [])]){
  const words=record.unsaved && record.data.get('words');
  if(!words || (field.value.trim() && field.value.trim()!==words.trim())) continue;
  if(!field.value.trim()){field.value=words;field.dispatchEvent(new Event('input'));}
  forgetGoWords(record.data);
  records.delete(id);
  const ask=record.data.get('ask'),message='Not sent: '+record.reason;
  if(answerNotices.get(item.dataset.key)?.get(ask)?.message.startsWith(message)) answerNotice(item,message,true,ask,true);
 }
}
function bindActionWordsRetries(item,view){
 const rowHost=rowIn(content,item.dataset.key) ?? item;
 const records=unresolvedActionWords.get(item.dataset.key);
 placeMissingPeople(rowHost);
 const detail=recordDetails(item);
 const source=detail?.querySelector('[data-saved-words-retries]');
 const host=detail?.querySelector('[data-feedback-form]') ?? source?.parentElement;
 if(!host) return;
 returnGoWords(rowHost,records,host.querySelector('textarea[name="words"]'));
 const previous=host.querySelector('[data-action-words-retries]');
 const works=source?.dataset.worksRetryRequests?.split(' ');
 const closed=item.dataset.state==='Closed' || Boolean(works);
 const signature=JSON.stringify([closed,works,...Array.from(records ?? [],([id,r])=>
  [id,Boolean(r.sending),Boolean(r.typedTell),Boolean(r.go),r.data.has('answer'),r.data.get('words'),r.preview,r.failed,r.saved,r.stored,r.lost])]);
 if(previous?.retrySignature===signature) return;
 previous?.remove();
 if(!records?.size) return;
 const controls=document.createElement('ul');
 controls.dataset.actionWordsRetries='';
 controls.retrySignature=signature;
 for(const [request,retry] of records){
  if(closed && !works?.includes(retry.go ? retry.data.get('ask') : request)) continue;
  // The server has no save of a lost Go, and it did not confirm the save of an unknown priority.
  const pending=retry.sending && !retry.lost && (!retry.priority || retry.saved || retry.preview);
  if(pending || retry.typedTell && !retry.failed?.length){
   const status=document.createElement('li');
   status.setAttribute('role','status');
   status.textContent=pending ? 'Saved. Delivery is pending.' : 'The sender has not confirmed delivery.';
   controls.append(status);
  }
  if(retry.sending) continue;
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
  words.textContent=wordsWithoutImages(retry.preview?.words ?? retry.data.get('words') ?? '');
  context.append(words);
  const button=document.createElement('button');
  button.type='button';
  button.textContent=retry.data.has('answer') ? 'Retry answer delivery' : retry.go ? 'Retry Go delivery' : 'Retry words';
  button.setAttribute('aria-describedby',context.id);
  button.onclick=async()=>{
   const current=unresolvedActionWords.get(item.dataset.key)?.get(request);
   if(!row.isConnected || !current || current.sending) return;
   if(current.lost){await sendLostGoWords(item,true);return;}
   if(current.go) answerNotice(item,'',true,current.data.get('ask'),true);
   await checkActionWords(item,view.startAction(item),current.data,{...current,view,retry:true});
  };
  row.append(context);
  if(retry.stored){
   const status=document.createElement('div');
   status.setAttribute('role','status');
   status.textContent='Saved. Delivery is pending.';
   row.append(status);
  }else if(retry.lost!=='unsent' && (!retry.go || retry.saved || retry.preview || retry.lost)) row.append(button);
  controls.append(row);
 }
 if(!controls.childElementCount) return;
 if(view!==tableView) nameOverlayFields(controls);
 host.append(controls);
}
function bindOpenActionWordsRetries(key){
 for(const view of [tableView,activeListCard()?.view]){
  const item=view?.openItem;
  if(item?.dataset.key===key) bindActionWordsRetries(item,view);
 }
}
function clearSavedWords(key,record){
 // The saved words can name the pictures that the box shows only as pictures.
 const sent=record.data.get('words') ?? record.preview?.words;
 if(!sent) return;
 const draft=drafts.get(key);
 const clear=draft?.words?.trim()===sent.trim();
 let notice;
 if(clear) drafts.set(key,{...draft,words:'',requestId:undefined});
 for(const item of studioCopies(key,tableView.openItem)){
  const form=recordDetails(item).querySelector('[data-feedback-form]');
  form?.clearSentWords?.(undefined,sent);
  notice ??= form?.querySelector('[data-send-status]');
  if(clear) drawItemDraft(item);
 }
 if(!clear) return;
 // The unsent words kept this row on the page.
 queueMicrotask(()=>{releaseDraftRows();tableView.apply(false);});
 try{repairRequests.rememberDraft(key,drafts.get(key));}
 catch(error){if(notice) showActionFailure(notice,error.message);}
}
const followedTells=new Set();
// The server can deliver the words after the first status read, also when the card is closed.
function followTell(item,key,identity,reads=0){
 if(!reads && followedTells.has(identity)) return;
 followedTells.add(identity);
 setTimeout(async()=>{
  const record=unresolvedActionWords.get(key)?.get(identity);
  if(!record || record.failed?.length){followedTells.delete(identity);return;}
  if(!record.sending && !pageRefresh.pageHidden())
   await restoreSavedWordsRetries(rowIn(content,key) ?? item,undefined,record);
  followTell(item,key,identity,reads+1);
 },[500,1000,2000,5000,10000][reads] ?? 15000);
}
const listCardIsOpen=key=>[tableView.openItem,activeListCard()?.item].some(item=>item?.dataset.key===key);
async function restoreSavedWordsRetries(item,source,retry,view=tableView,runningOnly=false){
 const key=item.dataset.key;
 if(readingSavedWords.has(key) || (!retry && (!source || source.hasAttribute('data-loaded')))) return;
 if(!source && retry.go) return;
 const checked=new Set();
 readingSavedWords.set(key,checked);
 const query=new URLSearchParams({'words-retries':'1'});
 if(source){
  for(const field of source.content.querySelectorAll('input')) query.set(field.name,field.value);
 }else{
  for(const name of ['keeper','id','request','token']) query.set(name,retry.data.get(name));
 }
 query.set('item-state',query.get('id'));
 try{
  const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal:listRequestSignal()});
  if(!response.ok) return;
  const {words_retries:retries,complete,missing=[],lost=[]}=await response.json();
  if(!Array.isArray(retries)) return;
  source?.toggleAttribute('data-loaded',complete===true);
  const records=unresolvedActionWords.get(key) ?? new Map();
  const pendingIds=new Set(),running=[];
  for(const {kind,fields,preview,delivery} of retries){
   const go=kind==='go',priority=kind==='priority',identity=go ? goWordsId(new URLSearchParams(fields)) : fields.request;
   pendingIds.add(identity);
   const existing=records.get(identity);
   if(checked.has(identity) || existing?.sending) continue;
   // This page made the send and waits for its result already.
   if(delivery && latestActionWordsChecks.has(key+'\n'+identity)) continue;
   if(delivery) running.push([identity,delivery]);
   else if(runningOnly && !retries.some(retry=>retry.delivery) && !listCardIsOpen(key)) continue;
   if(go && (delivery || preview.failed?.length))
    answerNotice(item,delivery ? '' : goMissing(preview),true,fields.ask,true);
   if(existing){
    Object.assign(existing,{lost:false,stored:false,unsaved:false,refused:'',preview});
    if(complete===true || preview.failed?.length) existing.failed=preview.failed;
    continue;
   }
   const data=new URLSearchParams(fields);
   if(go) data.set('page',location.href);
   const typedTell=kind==='tell';
   if(typedTell) data.set('words',preview.words);
   if(go) keepGoWords(data);
   records.set(identity,{data,path:go ? goPath : actionPath,go,priority,preview,typedTell,failed:preview.failed});
  }
  const field=recordDetails(item)?.querySelector('[data-feedback-form] textarea[name="words"]');
  if(complete===true){
   for(const [id,record] of records){
    if(record.sending || checked.has(id) || pendingIds.has(id)) continue;
    if(record.go && lost.includes(record.data.get('ask')) && !record.refused){record.lost=true;continue;}
    // The server did not list this Go, or refused its words. checkGoWords reads the state.
    if(record.go && (!record.preview || record.refused)) continue;
    if(record.priority){
     if(!latestActionWordsChecks.has(key+'\n'+id))
      void checkActionWords(item,null,record.data,{priority:true});
     continue;
    }
    if(record.typedTell) clearSavedWords(key,record);
    if(record.go){forgetGoWords(record.data);answerNotice(item,'',true,record.data.get('ask'),true);}
    records.delete(id);
   }
   const host=rowIn(content,key) ?? item;
   placeChoiceFailure(host,missing.length ? 'Not sent to '+missing.join(', ')+'.' : '');
   const line=host.querySelector('[data-choice-failure]');
   if(line) line.dataset.missing=JSON.stringify(missing);
  }
  if(records.size) unresolvedActionWords.set(key,records);else unresolvedActionWords.delete(key);
  const pending=retries.findLast(record=>record.kind==='tell' && !checked.has(record.fields.request));
  if(pending && field && !field.value && !drafts.get(key)?.stamp){
   field.value=pending.preview.words;
   field.dispatchEvent(new Event('input'));
  }
  // The send of these words runs now, so the page waits for its result.
  for(const [identity,check] of running){
   const record=records.get(identity);
   void checkActionWords(item,undefined,record.data,{...record,view,check,sending:true,unknown:false});
  }
  bindOpenActionWordsRetries(key);
  void sendLostGoWords(item);
 }catch(_){}finally{
  readingSavedWords.delete(key);
 }
}
// A send can still run after a page load. The row of a closed card then waits for the result of that send.
const sendsRead=new Set();
async function followRunningSend(row){
 const key=row.dataset.key;
 if(sendsRead.has(key) || !row.querySelector('[data-choice-failure]') &&
  !Object.values(JSON.parse(row.dataset.answerFailures ?? '{}')).some(Boolean)) return;
 sendsRead.add(key);
 try{
  const detail=document.createElement('template');
  detail.innerHTML=await readStudioDetail(actionPath+'?'+new URLSearchParams({item:key,detail:'1'}));
  // An open card reads the saved delivery itself.
  if(listCardIsOpen(key)) return;
  await restoreSavedWordsRetries(rowIn(content,key) ?? row,detail.content.querySelector('[data-saved-words-retries]'),undefined,tableView,true);
  placeMissingPeople(rowIn(content,key) ?? row);
 }catch(_){sendsRead.delete(key);}
}
// The words of a lost Go, and unsent words that no field can take, go to the item's producer. They never count as a Go.
async function sendLostGoWords(item,pressed=false){
 const key=item.dataset.key;
 for(const [id,record] of [...(unresolvedActionWords.get(key) ?? [])]){
  if(!record.lost || record.sending || !record.data.get('words')?.trim()) continue;
  // The server can have stored the last send of unsent words, so a read of the state comes first.
  if(record.lost==='unsent' && !record.read) continue;
  // The outbox sends these words again until the server answers, so only a refusal ends this send without a save.
  Object.assign(record,{sending:true,read:false});
  bindOpenActionWordsRetries(key);
  const body=new URLSearchParams(record.data);
  const unsent=record.lost==='unsent';
  body.set('delivery-mode',unsent ? 'unsent' : 'lost');
  const answer=pressed ? startAnswerRead(body,key,answerRequest(key,item)) : undefined;
  let refused=false,result;
  try{
   const response=await heldFetch(record.path,{method:'POST',body,signal:listRequestSignal(),keepalive:false,
    allowUndo:false,itemName:listItemName(key),buttonName:'Send words',requestTimeoutSeconds:listRequestSeconds()});
   refused=response.status>=400 && response.status<500;
   result=await response.json().catch(()=>null);
   const reason=response.ok ? '' : result?.reason || 'HTTP '+response.status;
   answer?.finish(result,response.ok);
   // A refusal can mean that the record is back, so checkGoWords reads the state once more. It never sends the words again.
   if(refused) Object.assign(record,unsent ? {lost:false,keepRefused:true} : {lost:false,refused:reason});
   if(reason) throw new Error(reason);
   dropGoWords(item,id,record);
   record.confirmed?.();
   refreshAfterListSave(true);
  }catch(error){
   answer?.finish(result,false);
   record.sending=false;
   if(pressed || !refused) answerNotice(item,goNotSent(error.message),true,record.data.get('ask'),!pressed);
  }
  bindOpenActionWordsRetries(key);
 }
}
// The outbox repeats a Go until the server answers, so these words can still arrive with their Go.
function savingGoWords(data){
 const identity=goWordsId(data);
 return [...saveOutbox.active.values()].some(entry=>{
  if(entry.final || entry.confirmed || !entry.body || entry.path!==new URL(goPath,location.href).pathname) return false;
  const body=new URLSearchParams(entry.body);
  return !body.has('delivery-mode') && goWordsId(body)===identity;
 });
}
// One request reads the state of all Go words that the page keeps.
let readingGoWords=false;
async function checkGoWords(){
 if(readingGoWords) return;
 const held=[];
 for(const [key,records] of unresolvedActionWords){
  const item=rowIn(content,key) ?? {dataset:{key,number:key.split('/L').at(-1)}};
  for(const [id,record] of records){
   if(!record.go || record.sending || !record.data.get('words')?.trim()) continue;
   // The retry list of the open card reads this Go now.
   if(record.preview && readingSavedWords.has(key)) continue;
   held.push({key,item,id,record});
  }
 }
 if(held.length){
  const body=new URLSearchParams();
  for(const {record} of held){
   const signed=new URLSearchParams({page:''});
   for(const name of ['keeper','id','ask','token','words','answer']) if(record.data.has(name)) signed.set(name,record.data.get(name));
   body.append('go-words',signed);
  }
  readingGoWords=true;
  try{
   const response=await fetch(goWordsPath,{method:'POST',body,signal:listRequestSignal()});
   const {go_words:states=[],closed=[],words_field:fields=[]}=response.ok ? await response.json() : {};
   const read=held.map((entry,index)=>({...entry,state:states[index],closed:closed[index]===true,
    wordsField:fields[index]===true})).filter(({key,id,record})=>
    unresolvedActionWords.get(key)?.get(id)===record && !record.sending);
   // Remove the delivered words first. A failure of other words of the same ask then stays on the page.
   for(const {key,item,id,record,state,closed,wordsField} of read){
    Object.assign(record,{closed,wordsField,read:false});
    if(state==='delivered'){
     dropGoWords(item,id,record,key);
     record.confirmed?.();
     bindOpenActionWordsRetries(key);
    }else if(state==='waiting' || state==='stored'){
     if(record.unsaved || record.unknown || record.lost || state==='stored' && !record.stored)
      answerNotice(item,state==='stored' ? 'Saved. Delivery is pending.' : 'The sender has not confirmed delivery.',true,record.data.get('ask'),true);
     Object.assign(record,{saved:state==='waiting',stored:state==='stored',lost:false,unsaved:false,unknown:false,absent:false,refused:''});
     bindOpenActionWordsRetries(key);
    }else if(state==='lost' && !record.refused) record.lost=true;
   }
   for(const {key,item,record,state} of read){
    if(!['lost','other','unsaved'].includes(state) || record.lost===true || saving || savingGoWords(record.data)) continue;
    // The first read can come before the save of a Go that another tab sent.
    if(!record.absent && !record.unsaved && !record.refused){record.absent=true;continue;}
    // An item can open again after a failed send, so each read decides again where the words go.
    Object.assign(record,{unsaved:true,lost:false,stored:false,saved:false,unknown:false});
    if(!record.keepRefused && noWordsField(item,record)){Object.assign(record,{unsaved:false,lost:'unsent',read:true});continue;}
    const kind=record.data.has('answer') ? 'answer' : 'Go';
    unsentGoNotice(item,record,record.refused ||
     (state==='other' ? 'Your words are not in the saved '+kind+'.' : 'The '+kind+' could not be saved. Try again.'));
    bindOpenActionWordsRetries(key);
   }
  }catch(_){}finally{readingGoWords=false;}
 }
 for(const item of new Map(held.map(({key,item})=>[key,item])).values()) void sendLostGoWords(item);
}
const goMissing=({what,failed})=>what+' Not sent to '+failed.join(', ')+'.';
async function checkActionWords(item,submission,data,{path=actionPath,go=false,check,unknown=false,retry=false,view=tableView,confirmed,
 typedTell=false,sending=false,priority=data.get('action')==='top'}={}){
 sending||=retry || typedTell;
 const key=item.dataset.key,identity=go ? goWordsId(data) : data.get('request'),ask=go ? data.get('ask') : identity;
 const replied=Boolean(check);
 readingSavedWords.get(key)?.add(identity);
 if(go) keepGoWords(data);
 const shownAnswer=new URLSearchParams();
 let answer=retry ? startAnswerRead(shownAnswer,key,answerRequest(key,item)) : undefined;
 const latestKey=key+'\n'+identity,latest={};
 latestActionWordsChecks.set(latestKey,latest);
 const previousRecords=unresolvedActionWords.get(key) ?? new Map();
 const previous=previousRecords.get(identity);
 const checking=priority || previous || typedTell || go && unknown ?
  {data,path,go,priority,typedTell,unknown:go && unknown,confirmed:confirmed ?? previous?.confirmed,preview:previous?.preview,failed:previous?.failed,saved:previous?.saved,
   sending:sending || Boolean(previous?.sending)} : undefined;
 if(checking){
  previousRecords.set(identity,checking);
  unresolvedActionWords.set(key,previousRecords);
  if(sending) bindOpenActionWordsRetries(key);
 }
 const readResult=retry=>{
  const options={signal:listRequestSignal()};
  if(go || retry){
   const request=new URLSearchParams(data);
   request.set(go ? 'delivery-mode' : 'action',go ? (retry ? 'retry' : 'status') : 'retry-words');
   if(priority && retry) request.set('priority-words','1');
   if(retry && shownAnswer.has('answer_read')) request.set('answer_read',shownAnswer.get('answer_read'));
   if(check) request.set('delivery',check);
   return heldFetch(path,{...options,method:'POST',body:request,keepalive:false,allowUndo:false,
    itemName:listItemName(key),buttonName:retry ? 'Retry' : data.get('answer'),requestTimeoutSeconds:listRequestSeconds()});
  }
  const query=new URLSearchParams({'item-state':data.get('id'),'words-status':'1'});
  for(const field of ['keeper','id','request','token']) query.set(field,data.get(field));
  if(check) query.set('delivery',check);
  return fetch(path+'?'+query,{...options,cache:'no-store'});
 };
 let result={},error='',neverSaved=false;
 try{
  let response=await readResult(retry);
  for(;;response=await readResult(false)){
   const payload=await response.json();
   if(!payload || typeof payload!=='object' || Array.isArray(payload))
    throw new Error('The saved words status is unavailable.');
   result=payload;
   // Only the reply tells if the server read the answers. A lost Go and absent words save nothing.
   answer?.finish(result,false);
   answer=undefined;
   neverSaved=go && unknown && response.status>=400 && response.status<500;
   if(!response.ok) throw new Error(result.reason || reviewUnreadableSave);
   // The send still runs. Read its result with the delivery key.
   if(result.words_delivery!=='pending') break;
   if(latestActionWordsChecks.get(latestKey)!==latest) return;
   check=result.delivery ?? check;
   if(checking?.sending && !checking.saved){checking.saved=true;bindOpenActionWordsRetries(key);}
  }
  if(priority && response.status!==200) throw new Error('The priority result is unavailable.');
  if(go && !result.send_failure && !['delivered','lost'].includes(result.words_delivery)) throw new Error('The sender has not confirmed delivery.');
  if(!Object.hasOwn(result,'words_receipt')){
   if(checking || go) throw new Error('The saved words status is unavailable.');
   return;
  }
 }catch(failure){error=failure.message;}
 answer?.finish(result,false);
 if(latestActionWordsChecks.get(latestKey)!==latest) return;
 latestActionWordsChecks.delete(latestKey);
 const records=unresolvedActionWords.get(key) ?? new Map();
 // checkGoWords can remove the Go words before this answer arrives. Another send of these words replaces the record.
 if(checking && records.get(identity)!==checking && (!go || error || records.has(identity))) return;
 readingSavedWords.get(key)?.add(identity);
 if(go && result.words_delivery==='lost'){
  records.set(identity,{data,path,go,preview:previous?.preview,failed:previous?.failed,confirmed:confirmed ?? previous?.confirmed,lost:true});
  unresolvedActionWords.set(key,records);
  await sendLostGoWords(item,retry);
  return;
 }
 if(go && !error && !result.send_failure) forgetGoWords(data);
 const priorityProof=priority && !error && result.priority_request===identity;
 const priorityRefused=priorityProof && result.priority_outcome==='not_saved' && result.words_receipt===false;
 const prioritySaved=priorityProof && result.priority_outcome==='saved' && result.words_receipt===true;
 const priorityDelivered=prioritySaved && result.words_delivery==='delivered';
 const saveUnconfirmed=priority && !prioritySaved && !priorityRefused;
 // A lost reply left the words in the box. This check can prove their save.
 if(!go && !typedTell && !replied && (priority ? prioritySaved : result.words_receipt)) clearSavedWords(key,{data});
 const message=priorityRefused ? 'The priority request did not apply.' :
  saveUnconfirmed ? 'The server has not confirmed the priority save.' :
  prioritySaved && !priorityDelivered ? (result.send_failure || 'The sender has not confirmed delivery.') :
  (unknown && !priority ? 'The action result is unknown. ' : '')+
   (error || result.send_failure || (result.words_receipt ? '' : 'No saved words delivery was found.'));
 const keep=typedTell ? result.words_delivery!=='delivered' : priority ? !priorityRefused && !priorityDelivered :
  (error || result.send_failure) && (result.words_receipt || check || retry || go && unknown);
 if(keep){
  const preview=result.words_retry_preview ?? records.get(identity)?.preview;
  const failed=!go && result.words_delivery==='failed' ?
   (preview?.failed ?? result.send_failure?.replace(/^Delivery failed: /,'').split(', ') ?? preview?.recipients) : previous?.failed;
  records.set(identity,{data,path:go ? path : actionPath,go,priority,preview,confirmed,typedTell,failed,unknown,absent:neverSaved,
   saved:Boolean(previous?.saved || check || result.words_receipt)});
 }else if(priority || result.words_receipt || !error){
  if(!go && result.words_delivery==='delivered') dropMissingPeople(key,reachedPeople(checking));
  records.delete(identity);
 }
 if(records.size) unresolvedActionWords.set(key,records);else unresolvedActionWords.delete(key);
 if(priorityRefused || priorityDelivered) forgetPriorityWords(key,identity);
 if(priority && (unknown || retry)) refreshAfterListSave(true);
 const active=view.openItem?.dataset.key===key ? view.openItem : item;
 bindOpenActionWordsRetries(key);
 if(view.openItem!==active) bindActionWordsRetries(active,view);
 if(typedTell){
  if(!keep){
   clearSavedWords(key,checking);
   refreshAfterListSave(true);
  }else{
   // followTell repeats a failed status read, so only a Retry that the server did not take shows its error.
   if(error && retry && !result.words_receipt) view.showActionResult(active,submission,'Item '+item.dataset.number,{kind:'failure',message:error});
   followTell(item,key,identity);
  }
  return;
 }
 if(go){
  // The delivery status can change. A refusal of Retry belongs to the press itself.
  if(retry && error){
   const label='Item '+item.dataset.number;
   const target=view.openItem ? view : tableView;
   target.showActionResult(target===view ? active : rowIn(content,key) ?? item,submission,label,
    {kind:'failure',message:error,hiddenMessage:label+': '+error});
   return;
  }
  if(message.trim()){
   const preview=result.words_retry_preview;
   // A failed Retry shows the same text as before the press.
   answerNotice(item,sending && preview?.failed?.length ? goMissing(preview) : goDeliveryNotice(result,message.trim()),
    true,ask,Boolean(result.send_failure));
   if(neverSaved || result.hold) void checkGoWords();
   return;
  }
  answerNotice(item,'',true,ask,true);
  confirmed?.();
 }
 if(submission===null) return;
 if(message.trim())
  view.showActionResult(active,submission,'Item '+item.dataset.number,{kind:'failure',message:message.trim()});
 else if(sending && (!priority || priorityDelivered))
  view.showActionResult(active,submission,'Item '+item.dataset.number,{kind:'success',message:'Sent the saved words.'});
}

document.addEventListener('keydown',event=>{
 const link=event.target.closest?.('[data-wait-cell] a');
 if(link && event.key===' '){event.preventDefault();if(!event.repeat) link.click();}
});
document.addEventListener('click',event=>{
 const button=event.target.closest?.('[data-wait-title],[data-wait-answer],[data-wait-open]');
 if(!button || event.defaultPrevented) return;
 const item=recordFromDetail(button),key=item.dataset.key;
 if(button.hasAttribute('data-wait-title')){
  item.querySelector('.list-toggle').click();
  return;
 }
 void showListCard(key,'#'+item.dataset.number+' '+item.querySelector('[data-wait-title]').textContent,
  {key,restore:()=>button.focus({preventScroll:true})},{answer:button.dataset.waitAnswer});
});
function placeAnswerNotice(key){
 const notices=answerNotices.get(key);
 if(notices) for(const notice of notices.values()) placeOneAnswer(key,notice);
}
function placeOneAnswer(key,notice){
 const ask=notice.ask;
 const row=rowIn(content,key),dialog=activeListCard()?.item;
 const card=dialog?.dataset.key===key ? dialog : null;
 const wide=[...row?.querySelectorAll('.wait-item') ?? []].find(node=>
  node.querySelector('[data-go-form]')?.elements.ask.value===ask)?.querySelector('.for-you-notice');
 const state=row?.querySelector('.list-row [data-label="State"]');
 const success=!notice.failure;
 const detail=recordDetails(card) ?? (recordIsOpen(row) ? recordDetails(row) : null);
 const visible=row && !row.hidden && !row.closest('[hidden]');
 const useWide=visible && !detail && !waitsHeading().hidden && wide;
 if(wide){
  showActionFailure(wide,success || useWide ? notice.message : '');
  wide.setAttribute('role',success ? 'status' : 'alert');
 }
 if(success){
  const places=new Set([state,recordDetails(row),detail]);
  for(const place of places) place?.querySelector('[data-answer-notice]')?.remove();
  for(const place of places){
   if(!place || (place!==state && !place.firstElementChild)) continue;
   const line=document.createElement('p');
   line.dataset.answerNotice='';
   line.setAttribute('role','status');
   line.textContent=notice.message;
   if(place===state) state.append(line);
   else (place.querySelector('.list-asks') ?? place).prepend(line);
  }
  return;
 }
 const line=notice.line;
 if(useWide){
  line.remove();
  return;
 }
 const cell=visible && !waitsHeading().hidden ? row.querySelector('[data-wait-cell]') : null;
 const target=detail?.querySelector('[data-ask='+CSS.escape(ask)+']') ?? detail ?? cell ?? (visible ? state : null);
 const message=target ? notice.message : notice.message+' (item '+notice.number+')';
 if(line.textContent!==message) line.textContent=message;
 if(target){
  if(line.parentNode!==target) target===detail ? detail.prepend(line) : target.append(line);
 }else if(line.parentNode!==content.parentNode) content.before(line);
}
function answerNotice(item,message,failure=true,ask='',saved=false){
 const {key,number}=item.dataset;
 const notices=answerNotices.get(key) ?? new Map();
 const previous=notices.get(ask);
 if(saved && previous?.message===message) return;
 if(!saved && !message && previous?.saved) return;
 if(!failure && [...notices.values()].some(other=>other.failure && other.ask!==ask)) return;
 for(const host of [rowIn(content,key),activeListCard()?.item]){
  if(host?.dataset.key===key) host.querySelectorAll('[data-answer-notice]').forEach(line=>line.remove());
 }
 for(const [id,old] of notices){
  if(id!==ask && (old.saved || saved)) continue;
  old.line?.remove();
  for(const node of rowIn(content,key)?.querySelectorAll('.wait-item') ?? [])
   if(node.querySelector('[data-go-form]')?.elements.ask.value===id) showActionFailure(node.querySelector('.for-you-notice'),'');
  notices.delete(id);
 }
 if(message){
  const line=document.createElement('p');
  line.className='go-failure';
  line.setAttribute('role','alert');
  notices.set(ask,{message,failure,number,line,ask,saved});
 }
 if(notices.size) answerNotices.set(key,notices);else answerNotices.delete(key);
 placeAnswerNotice(key);
}
// A card can load while its approval is in flight. Keep the waits until the server accepts them.
function approvalState(row){
 if(!approvalStates.has(row)){
  const waits=new Set(row.querySelectorAll('[data-wait-cell] .wait-item'));
  const blocked=new Map();
  let before=null;
  // An item with no other wait is out of Needs me while its last answer is saved.
  function showWaits(){
   if([...waits].some(node=>node.parentNode)){
    if(before) Object.assign(row.dataset,before);
    before=null;
    return;
   }
   before={needsMe:row.dataset.needsMe,openAsk:row.dataset.openAsk};
   row.dataset.needsMe=row.dataset.openAsk='false';
  }
  function sync(item){
   for(const box of recordDetails(item)?.querySelectorAll('[data-ask]') ?? []){
    const press=blocked.get(box.dataset.ask);
    if(press) place(box,press);
    else if(blocked.has(box.dataset.ask)) box.remove();
   }
  }
  // A comment holds the place of a box that is away. A box that is back for an unsaved press has no buttons.
  function place(box,{gaps,unsaved}){
   const gap=gaps.get(box);
   for(const form of box.querySelectorAll('[data-go-form]')) form.toggleAttribute('data-send-pending',unsaved);
   if(unsaved){
    gap?.replaceWith(box);
    gaps.set(box,null);
   }else if(!gap){
    // The text of this press ends when its box goes away.
    showSavedAnswer(box);
    const comment=document.createComment('Approval');
    box.replaceWith(comment);
    gaps.set(box,comment);
   }
  }
  function begin(id){
   if(blocked.has(id)) return;
   const press={gaps:new Map(),unsaved:false};
   blocked.set(id,press);
   const wait=[...waits].find(node=>node.querySelector('[data-go-form]')?.elements.ask.value===id);
   function leave(){
    if(!wait || row.querySelector('.wait-item')) return;
    if(!waitsHeading().hidden && !row.hidden) row.dataset.sendHeld='';
    showWaits();
    tableView.applyAction();
   }
   if(wait) place(wait,press);
   sync(row);
   const dialog=activeListCard()?.item;
   if(dialog?.dataset.key===row.dataset.key) sync(dialog);
   leave();
   return {show(unsaved){
    if(press.unsaved===unsaved) return;
    press.unsaved=unsaved;
    for(const box of press.gaps.keys()) place(box,press);
    if(!unsaved){leave();return;}
    delete row.dataset.sendHeld;
    if(wait) showWaits();
   },finish(saved){
    if(saved){
     waits.delete(wait);
     for(const [box,gap] of press.gaps) (gap ?? box).remove();
     blocked.set(id,null);
    }else{
     blocked.delete(id);
     press.unsaved=true;
     for(const box of press.gaps.keys()){
      place(box,press);
      for(const form of box.querySelectorAll('[data-go-form]')) form.removeAttribute('data-send-pending');
     }
     if(wait) showWaits();
    }
    const remaining=[...waits];
    if(remaining.length){
     row.dataset.waitStart=String(Math.min(...remaining.map(node=>Number(node.dataset.waitStart))));
     row.dataset.waitAsks=JSON.stringify(remaining.map(node=>node.dataset.waitAsk));
    }else{
     delete row.dataset.waitStart;
     delete row.dataset.waitAsks;
    }
    if(!remaining.length || remaining.some(node=>node.parentNode)) delete row.dataset.sendHeld;
    return {needs_me:String(remaining.length>0),open_ask:String(remaining.some(node=>node.querySelector('[data-go-form]')))};
   }};
  }
  approvalStates.set(row,{begin,sync,showWaits});
 }
 return approvalStates.get(row);
}
document.addEventListener('submit',async event=>{
 const form=event.target instanceof Element ? event.target.closest('form[data-go-form]') : null;
 if(!form) return;
 const view=listOverlay.contains(form) ? activeListCard()?.view : tableView;
 if(!view || (view===tableView && !content.contains(form))) return;
 event.preventDefault();
 const wide=form.closest('.wait-item');
 const box=wide ?? form.closest('[data-ask]');
 const data=new URLSearchParams(new FormData(form,event.submitter)),path=form.action;
 data.set('page',location.href);
 const item=recordFromDetail(form),key=item.dataset.key;
 const hadFocus=box.contains(document.activeElement);
 const row=view===tableView ? item : rowIn(content,key) ?? item;
 const dialog=activeListCard()?.item;
 const card=dialog?.dataset.key===key ? dialog : !wide || recordIsOpen(item) ? item : null;
 const feedback=recordDetails(card)?.querySelector('[data-feedback-form]');
 const draft=feedback?.captureWords?.();
 data.set('words',draft?.words ?? '');
 const pressed=event.submitter;
 const ask=data.get('ask');
 answerNotice(item,'',true,ask);
 const approval=approvalState(row).begin(ask);
 if(!approval) return;
 const {finish}=approval;
 startListSave();
 keepGoWords(data);
 // The window item still has the state before this answer, so it does not change the List row.
 const submission=view.startAction(item,{redraw:view===tableView});
 const answer=readAnswer(key);
 let refreshListToken=false,result;
 try{
  result=await followSend(key,follow=>sendGoAnswer(path,data,()=>{},(reason,refused)=>{
   finish(false);
   answer.end(false);
   if(refused) draft?.returned();
   refreshListToken=refused && (reason===listTokenRefusal || reason==='This question changed. Your answer was not sent.');
   const message=data.has('answer') && refused && !data.get('words').trim() ? reason :
    goNotSent(reason,unsentListWords(reason,data.get('words')));
   tableView.applyAction();
   answerNotice(item,message,true,ask);
   if(hadFocus) void view.settled().then(()=>{
    if(listOwnsFocus() && document.activeElement===document.body) pressed?.focus();
   });
   if(refused) unsentGoWords(item,data,reason);
   else if(data.get('words').trim())
    void checkActionWords(item,submission,data,{path,go:true,unknown:true});
  },message=>answerNotice(item,message,true,ask,true),listItemName(key),
   pressed?.textContent.trim() || data.get('answer'),id=>{follow(id);draft?.sending(id);}),approval.show);
  if(!result) return;
  if(result.applied===false){
   finish(false);
   // The item holds the words of an action that did not apply.
   if(result.words_saved) draft?.clear();else draft?.returned();
   tableView.applyAction();
   return;
  }
  const state=finish(true);
  const confirmed=()=>{
   draft?.clear();
   if(result.saved_answer) answerNotice(item,'You answered '+result.saved_answer+'.',false,ask);
  };
  if(result.words_receipt) void checkActionWords(item,submission,data,{path,go:true,check:result.delivery,confirmed});
  else if(result.words_saved || !data.get('words').trim()) forgetGoWords(data);
  else void checkActionWords(item,submission,data,{path,go:true,unknown:true,confirmed});
  if(!(result.words_receipt || data.get('words').trim() && !result.words_saved)) confirmed();
  tableView.preserveRecordRowTop(()=>{
   const updated={...result,...state};
   if(result.item_state==='Closed' || result.parked==='true' || result.needs_me==='false') updated.needs_me='false';
   applyListReply(row,updated);
   row.dataset.openAsk=state.open_ask;
   for(const target of new Set([row,item])){
    recordDetails(target)?.querySelector('[data-feedback-form]')?.applySavedState?.(updated);
   }
   approvalState(row).showWaits();
   tableView.applyAction();
   if(row.hidden && !rowHasWords(row) && tableView.opened.has(key)){tableView.closeCard(key);tableView.applyAction();}
  });
  if(hadFocus && listOwnsFocus()){
   if(item.hidden) focusAfterQuestion(wide ? null : item);
   else if(wide) visibleRowControl(item)?.focus();
   else (recordDetails(item)?.querySelector('[data-go-form] button') ?? item.querySelector('.list-toggle')).focus();
  }
 }finally{
  answer.end(Boolean(result) && result.applied!==false,result);
  saving--;
  if(refreshListToken && view!==tableView) void pageRefresh.refresh(true);
  else refreshAfterListSave(Boolean(result) || refreshListToken);
 }
});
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
async function readListAnswer(url){
 try{
  const answer=await continuedFetch(url,{},()=>!pageRefresh.pageHidden());
  if(answer?.response.ok) return await readCompleteDetail(answer.response,'The counts are unavailable.');
 }catch(_){}
 return undefined;
}
async function refreshListCounts(source){
 const pendingRows=()=>[...content.querySelectorAll('[data-list-review-version]')];
 const versions=new Map(pendingRows().map(row=>[row.dataset.key,row.dataset.listReviewVersion]));
 const saveVersion=reviewSaveVersion,listVersion=listSaveVersion,savingAtStart=saving;
 let updates=new Map();
 const covers=row=>{
  if(saveVersion!==reviewSaveVersion) return false;
  const {key,listReviewVersion:version}=row.dataset;
  if(versions.get(key)===version) return true;
  // A row that came during the read takes the answer for its version if no save ran.
  return !savingAtStart && !saving && listVersion===listSaveVersion &&
   updates.get(key)?.dataset.listReviewVersion===version;
 };
 try{
  const markup=await readListAnswer(source.dataset.listCountsUrl);
  await waitForStudioPointerHold();
  // A failed read keeps the rows on Checking; the next page refresh reads them again.
  if(markup===undefined) return;
  // A refresh during a slow read replaces the source. Show the status that the read found and read again.
  const latest=source===listCountsSource();
  const failure=content.querySelector('[data-list-linked-read-failure]');
  tableView.preserveRecordRowTop(()=>{
   updates=fillListCounts(source,markup);
   // The page snapshot does not include a status that it did not wait for, so each later answer replaces that status.
   for(const row of content.querySelectorAll('[data-list-review-read]')){
    const version=row.dataset.listReviewRead;
    if(updates.get(row.dataset.key)?.dataset.listReviewVersion===version) row.dataset.listReviewVersion=version;
   }
   const rows=pendingRows().filter(covers);
   if(latest && failure) failure.hidden=!rows.length || !source.querySelector('[data-list-review-read-error]');
   updateLinkedRows(rows,updates,latest);
  });
  return latest;
 }catch(_){}finally{
  listCounts=null;
  if(source!==listCountsSource() || pendingRows().some(row=>!covers(row))) await loadListCounts();
 }
}
// The Closed rows that show now get their linked Review status from their own read, so the counts never wait for them.
// Keep the latest answer: a new copy of a row, the open item and a row that shows later all take it at once.
let closedReviews=new Map(),closedReviewsRead=null,closedReviewsFor='',closedReviewTurn=0;
const closedReviewId=row=>JSON.stringify([row.dataset.key,row.dataset.closedReviewVersion]);
function shownClosedReviewRows(){
 const rows=[...content.querySelectorAll('[data-closed-review-version]:not([hidden])')],overlay=activeListCard()?.item;
 return overlay?.dataset.closedReviewVersion ? [...rows,overlay] : rows;
}
function showClosedReviews(rows){
 const changed=rows.map(row=>[row.querySelector('[data-list-review-summary]'),closedReviews.get(closedReviewId(row))])
  .filter(([summary,status])=>summary && status!==undefined && summary.innerHTML!==status);
 if(!changed.length) return;
 const restoreFocus=closedRowFocus();
 tableView.preserveRecordRowTop(()=>{
  for(const [summary,status] of changed) summary.innerHTML=status;
 });
 restoreFocus();
}
function loadClosedReviews(){
 const rows=shownClosedReviewRows();
 showClosedReviews(rows);
 // Each page refresh and each saved review asks for one new read while a Closed row shows.
 const wanted=reviewSaveVersion+'/'+closedReviewTurn;
 if(closedReviewsRead || !rows.length || !content.dataset.closedReviewsUrl ||
    (closedReviewsFor===wanted && rows.every(row=>closedReviews.has(closedReviewId(row))))) return;
 closedReviewsFor=wanted;
 closedReviewsRead=readClosedReviews(new Set(rows.map(closedReviewId)),reviewSaveVersion).catch(()=>false).then(read=>{
  closedReviewsRead=null;
  if(read || closedReviewsFor!==reviewSaveVersion+'/'+closedReviewTurn) loadClosedReviews();
 });
}
// A failed read keeps the rows as they are; the next page refresh reads them again.
async function readClosedReviews(asked,saveVersion){
 const markup=await readListAnswer(content.dataset.closedReviewsUrl);
 await waitForStudioPointerHold();
 if(markup===undefined || saveVersion!==reviewSaveVersion) return false;
 const answer=document.createElement('template');
 answer.innerHTML=markup;
 const latest=new Map();
 for(const [key,update] of takeReviewUpdates(answer.content))
  latest.set(JSON.stringify([key,update.dataset.listReviewVersion]),
   update.content.querySelector('[data-list-review-summary]').innerHTML);
 for(const row of shownClosedReviewRows()){
  const id=closedReviewId(row),summary=row.querySelector('[data-list-review-summary]');
  // A status that the answer lacks stays as it is, so the row asks for no more reads now.
  if(asked.has(id) && !latest.has(id))
   latest.set(id,closedReviews.get(id) ?? (summary?.dataset.listReviewSummary || summary?.innerHTML || ''));
 }
 closedReviews=latest;
 return true;
}
function takeReviewUpdates(answer){
 const updates=new Map();
 for(const update of answer.querySelectorAll('template[data-list-review-key]')){
  updates.set(decodeURIComponent(update.dataset.listReviewKey),update);
  update.remove();
 }
 return updates;
}
function fillListCounts(footer,markup){
 footer.innerHTML=markup;
 for(const retry of footer.querySelectorAll('[data-retry-list-read]'))
  retry.onclick=()=>void retryListRead(retry,loadListCounts);
 return takeReviewUpdates(footer);
}
function updateLinkedRows(rows,updates,latest){
 const overlay=activeListCard()?.item;
 for(const row of rows){
  const version=row.dataset.listReviewVersion;
  if(!version) continue;
  const update=updates.get(row.dataset.key);
  applyLinkedReviewUpdate(row,update,tableView,latest);
  if(overlay?.dataset.key===row.dataset.key &&
     (overlay.dataset.listReviewVersion ?? overlay.dataset.listReviewRead)===version)
   applyLinkedReviewUpdate(overlay,update,activeListCard().view,latest);
 }
}
function applyLinkedReviewUpdate(row,update,view,latest){
 const summary=row.querySelector('[data-list-review-summary]');
 const version=row.dataset.listReviewVersion ?? row.dataset.listReviewRead;
 if(!update || update.dataset.listReviewVersion!==version){
  if(latest && summary?.dataset.listReviewSummary) summary.textContent=summary.dataset.listReviewSummary;
  return;
 }
 if(summary){
  const status=update.content.querySelector('[data-list-review-summary]').innerHTML;
  // The same status keeps the link that has the focus.
  if(summary.innerHTML!==status) summary.innerHTML=status;
  if(latest) summary.dataset.listReviewSummary='';
 }
 presentReviewLinks(row,update.content.querySelector('[data-list-review-links]'),view);
 if(latest && !update.hasAttribute('data-list-review-read-incomplete')){
  delete row.dataset.listReviewVersion;
  row.dataset.listReviewRead=version;
 }
}
function keepRowBelowHeader(update){
 if(!tableView.openItem) return update();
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
function applyStudioDelta(list,shown,delta){
 const table=studioTable(list);
 if(!table || !shown?.rows || shown.etag!==delta.base) throw new Error('The Studio refresh has no matching page.');
 table.insertAdjacentHTML('beforeend',delta.rows);
 const rows=new Map(shown.rows);
 for(const key of delta.removed) rows.delete(key);
 for(const [key,index] of studioRows(list,shown.etag)) rows.set(key,index);
 const next=delta.order ? new Map(delta.order) : rows;
 if(next.size!==rows.size || (delta.order && next.size!==delta.order.length))
  throw new Error('The Studio refresh is missing a row.');
 // Leave the displayed rows in place until all holds and asynchronous reads finish.
 const available=new Map(Array.from(content.querySelectorAll('[data-list-item]'),row=>[row.dataset.key,row]));
 list.studioUpdates=!delta.order && !content.querySelector('[data-linked-item] [data-list-item]') ?
  [...table.tBodies].map(row=>[available.get(decodeURIComponent(row.dataset.key)),row]) : null;
 for(const row of table.tBodies) available.set(decodeURIComponent(row.dataset.key),row);
 const ordered=new Map();
 for(const [key,index] of next){
  const row=available.get(decodeURIComponent(key));
  if(!row || !rows.has(key)) throw new Error('The Studio refresh has an invalid row order.');
  ordered.set(row,index);
 }
 list.studioRows=ordered;
 list.sameShell=delta.sameShell;
 return next;
}
function installStudioRows(list){
 if(!list.studioRows) return;
 const table=studioTable(content),incoming=studioTable(list);
 const kept=list.studioRows;
 // Leave removed rows in the previous list so keepClosedRows can retain newly closed items.
 const previous=table.parentNode;
 for(const row of [...incoming.tBodies]) if(row.hasAttribute('data-closed-row')) kept.set(row,Number(row.dataset.order));
 incoming.replaceWith(table);
 previous.append(incoming);
 table.tHead.replaceWith(incoming.tHead);
 for(const row of [...table.tBodies]) if(!kept.has(row)) incoming.append(row);
 for(const [row,index] of kept){
  if(row.parentNode!==table) table.append(row);
  if(Number(row.dataset.order)!==index) row.dataset.order=index;
 }
 delete list.studioRows;
}
// Keep the live table attached. Moving it to the parsed document invalidates every row's layout.
function patchStudioList(fresh){
 const table=studioTable(content),incoming=studioTable(fresh);
 const wrapper=table.parentNode,placeholder=incoming.parentNode;
 for(const [old,row] of fresh.studioUpdates) old.replaceWith(row);
 table.tHead.replaceWith(incoming.tHead);
 wrapper.querySelector('[data-empty]').replaceWith(placeholder.querySelector('[data-empty]'));
 const top=content.querySelector('.page-top');
 for(const child of [...content.children]) if(child!==top && child!==wrapper) child.remove();
 fresh.querySelector('.page-top').remove();
 while(placeholder.previousSibling) top.after(placeholder.previousSibling);
 while(placeholder.nextSibling) wrapper.after(placeholder.nextSibling);
 for(const name of ['--list-owner-width','--list-state-width','--list-next-width'])
  fresh.style.setProperty(name,content.style.getPropertyValue(name));
 fresh.dataset.selectedProducer=content.dataset.selectedProducer;
 for(const {name} of [...content.attributes]) if(!fresh.hasAttribute(name)) content.removeAttribute(name);
 for(const {name,value} of fresh.attributes) if(content.getAttribute(name)!==value) content.setAttribute(name,value);
 listAliases.set(content,listAliases.get(fresh));
}
function finishListRefresh(){
 void loadListCounts();
 closedReviewTurn++;
 loadClosedRowsWhenShown();
 activeReview()?.frame.contentWindow?.postMessage('console-shown',location.origin);
 showActionFailure(reviewRefreshError);
}
async function refresh(_supersede=false,current=()=>true,pauseForTyping=()=>{}){
 const saveVersion=listSaveVersion,savingAtStart=saving;
 const saveAllowsApply=()=>{
  if(saveVersion===listSaveVersion && savingAtStart===saving) return !saving;
  refreshAfterListSave(true);
  return false;
 };
 const delivery=tableView.deliveryRequest();
 const params=new URLSearchParams();
 if(delivery) params.set('delivery',delivery.delivery);
 const query=params.size ? '?'+params : '';
 const shown=!query && !refreshNeeded && !parkExpiryOwed && !activeDialogCard &&
  shownVersion?.saveVersion===listSaveVersion ? shownVersion : null;
 const etag=shown?.etag;
 const headers=etag ? {'If-None-Match':etag} : {};
 if(shown?.rows && !pendingStudioRows.size) headers[studioDeltaHeader]='1';
 const requestStarted=performance.now();
 async function applyDelivery(response){
  const seenHeader=response.headers?.get("''' + DELIVERED_SEEN_HEADER + r'''");
  const finished=delivery && response.headers?.get('X-Item-Delivery-Pending')==='false';
  if(seenHeader){
   await waitForStudioPointerHold();
   if(!current() || pageRefresh.pageHidden()) return;
   applyDeliveredSeen(seenHeader);
  }
  if(finished){
   if(!seenHeader) await waitForStudioPointerHold();
   if(current() && !pageRefresh.pageHidden()) tableView.finishDeliveryWindow(delivery);
  }
 }
 const answer=await continuedFetch(location.pathname+query,headers,()=>current() && !pageRefresh.pageHidden(),applyDelivery);
 if(!answer) return;
 const {response,signal}=answer;
 const unchanged=Boolean(etag && response.status===304 && response.headers.get('ETag')===etag);
 if(!response.ok && !unchanged) throw new Error('HTTP '+response.status);
 const answeredAt=Date.now()/1000;
 void linkedReviewSaveReports.flush();
 const timing=response.headers?.get("''' + studio_page.RENDER_HEADER + r'''");
 const [seconds,renderMedian,renderCount]=timing?.split(',') ?? [];
 const requestFacts=timing ? {renderSeconds:Number(seconds),renderMedian,renderCount} : {};
 const partial=response.headers?.get('Content-Type')===studioDeltaMedia;
 const delta=partial ? await response.json() : null;
 const markup=unchanged ? '' : delta ? delta.shell : await readCompleteDetail(response,'The Studio page is not available.');
 const beforeParse=pauseForTyping();
 if(beforeParse) await beforeParse;
 if(!current()) return;
 const page=unchanged ? null : new DOMParser().parseFromString(markup,'text/html');
 const fresh=page?.querySelector('[data-list]');
 await tableView.settled();
 let beforeApply=pauseForTyping();
 if(beforeApply) await beforeApply;
 if(!current()) return;
 await applyDelivery(response);
 if(!current() || pageRefresh.pageHidden()) return;
 const newer=reloadForNewScript(page ?? studioStatus.dataset.scriptVersion,()=>saving>0 || unsavedItems().size>0 || studioPointerHold || listEditorOpen() ||
  sequenceFieldInUse(tableView.openItem));
 if(newer || !saveAllowsApply()) return newer;
 const freshEtag=page?.querySelector('[data-page-status]')?.dataset.studioEtag;
 let rows;
 try{
  rows=delta ? applyStudioDelta(fresh,shown,delta) : studioRows(fresh,freshEtag);
 }catch(error){refreshNeeded=true;throw error;}
 if(fresh) decodeListKeys(fresh);
 const currentCard=activeListCard()?.item ?? tableView.openItem;
 if(currentCard){
  const retry=[...(unresolvedActionWords.get(currentCard.dataset.key)?.values() ?? [])].find(record=>!record.sending && !record.lost);
  void restoreSavedWordsRetries(currentCard,recordDetails(currentCard)?.querySelector('[data-saved-words-retries]'),retry,activeListCard()?.view);
  void sendLostGoWords(currentCard);
 }
 void checkGoWords();
 const readPresses=()=>waitingRows.read(response.headers?.get("''' + waiting_presses.HEADER + r'''"),requestStarted);
 if(listOverlayBlocksRefresh()){
  const {item,view}=activeListCard();
  if(!item) return;
  closedReviewTurn++;
  loadClosedReviews();
  const revision=item.dataset.detailRevision;
  const overlayCurrent=()=>current() && saveAllowsApply() && view.openItem===item &&
   item.dataset.detailRevision===revision;
  let snapshot=fresh && rowIn(fresh,item.dataset.key);
  if(!snapshot && fresh && hasClosedRow(fresh,item.dataset.key)){
   try{snapshot=await readListRow(item.dataset.key,signal);}catch(_){return;}
  }
  if(!snapshot || !overlayCurrent()) return;
  if(listEditorOpen(item)){
   refreshQueuedWork(item,snapshot);
   return;
  }
  // The rows show the change after the dialog closes.
  if(readPresses()) refreshNeeded=true;
  if(unsavedItems().has(item.dataset.key)){
   markSavedAnswers([item]);
   return;
  }
  restoreAnswerFailures([snapshot]);
  // The table carries no detail, so load the overlay item's detail before the compare.
  if(!recordDetails(snapshot).firstElementChild){
   if(snapshot.dataset.listCardVersion===item.dataset.listCardVersion){
    markSavedAnswers([item]);
    return;
   }
   try{recordDetails(snapshot).innerHTML=await readListDetail(snapshot.dataset.key,snapshot.dataset.listCardVersion);}
   catch(_){return;}
   if(!overlayCurrent() || listEditorOpen(item)) return;
  }
  await refreshListOverlay(item,view,{snapshot,current:()=>overlayCurrent() && !listEditorOpen(item)});
  return;
 }
 const held=()=>!saveAllowsApply() || editorHoldsRefresh() ||
  document.querySelector('.schedule-dialog[open]') ||
  parkPickerBlocksRefresh() || listOverlayBlocksRefresh() || sequenceFieldHoldsRefresh(tableView) ||
  (!_supersede && document.activeElement?.closest('[data-studio-question-card]') &&
   !hasStudioQuestionUpdate(tableView.openItem,fresh && tableView.openItem &&
    rowIn(fresh,tableView.openItem.dataset.key)));
 if(held()) return newer;
 if(unchanged){
  // The server confirms that the first page is current.
  delete studioStatus.dataset.studioOld;
  if(readPresses()){
   tableView.apply(false);
   markSavedAnswers();
  }
  loadDraftRows();
  if(closedRowsFailed) loadClosedRowsWhenShown();
  if(content.querySelector('[data-list-review-version]')) void loadListCounts();
  closedReviewTurn++;
  loadClosedReviews();
  activeReview()?.frame.contentWindow?.postMessage('console-shown',location.origin);
  return {...shown.facts,...requestFacts,answeredAt,aroundStatusDraw:keepRowBelowHeader};
 }
 if(!fresh) throw new Error('The page has no list.');
 const open=tableView.openItem;
 if(open && !rowIn(fresh,open.dataset.key) && (hasClosedRow(fresh,open.dataset.key) || open.dataset.closedRow!==undefined)){
  const closed=await readListRow(open.dataset.key,signal).catch(()=>null);
  if(!current() || held() || open!==tableView.openItem) return newer;
  if(closed){
   closed.dataset.closedRow='';
   fresh.querySelector('.list-table table').append(closed);
  }
 }
 const overlay=activeListCard()?.item;
 const pending=[open,overlay].map(item=>{
  const next=item && rowIn(fresh,item.dataset.key);
  if(!next || recordDetails(next).firstElementChild ||
     (item===open && (!recordDetails(item).querySelector('[data-list-item-content]') ||
      next.dataset.listCardVersion===item.dataset.listCardVersion))) return;
  const question=pendingStudioQuestionUpdate?.latest;
  if(pendingStudioQuestionUpdate?.item===item && question.dataset.listCardVersion===next.dataset.listCardVersion){
   recordDetails(next).innerHTML=recordDetails(question).innerHTML;
   return;
  }
  return readListDetail(next.dataset.key,next.dataset.listCardVersion).then(text=>{
   recordDetails(next).innerHTML=text;
  },()=>{});
 }).filter(Boolean);
 if(pending.length){
  await Promise.all(pending);
  await tableView.settled();
  beforeApply=pauseForTyping();
  if(beforeApply) await beforeApply;
  if(!current() || held()) return newer;
 }
 const facts={...pageRefreshFacts(page),...requestFacts};
 await waitForStudioPointerHold();
 if(!current() || held() || tableView.openItem!==open || activeListCard()?.item!==overlay) return newer;
 readPresses();
 // The next refresh repeats a failed read of the closed row or its detail.
 const closedReadFailed=Boolean(open && open.dataset.state!=='Closed' && hasClosedRow(fresh,open.dataset.key) &&
  !recordDetails(rowIn(fresh,open.dataset.key))?.firstElementChild);
 keepRowBelowHeader(()=>applyListSnapshot(fresh));
 markSavedAnswers();
 delete studioStatus.dataset.studioOld;
 refreshNeeded=closedReadFailed;
 resumeQuestionFocus();
 shownVersion=studioVersion(freshEtag,facts,rows);
 finishListRefresh();
 scheduleParkExpiry(facts,requestStarted);
 return {...facts,answeredAt:shownVersion ? answeredAt : undefined,aroundStatusDraw:keepRowBelowHeader};
}
function applyListSnapshot(fresh){
 tagRequests.clear();
 releaseSavedAnswerReads();
 replaceListRows(fresh);
 restoreAnswerFailures();
 for(const key of answerNotices.keys()){
  const row=rowIn(content,key);
  if(row || [...answerNotices.get(key).values()].some(notice=>notice.failure)) placeAnswerNotice(key);
  else answerNotices.delete(key);
 }
}
/** Put the present row of each press that is not saved in place of its fresh row, so the buttons of the press do not come back. */
function keepUnsavedRows(fresh,unsaved){
 const rows=fresh.studioRows;
 for(const key of unsaved){
  const row=rowIn(content,key);
  if(!row) continue;
  const freshKey=resolveListKey(fresh,key);
  const next=rows ? [...rows.keys()].find(other=>other.dataset.key===freshKey) : rowIn(fresh,key);
  row.dataset.key=freshKey;
  if(next===row) continue;
  if(next) row.dataset.order=next.dataset.order;
  if(rows){
   rows.set(row,rows.get(next) ?? Number(row.dataset.order));
   rows.delete(next);
   // The Closed row of an open item is not in the map.
   if(!next) rowIn(fresh,key)?.remove();
  }else if(next) next.replaceWith(row);
  else studioTable(fresh).append(row);
 }
}
function replaceListRows(fresh){
 const unsaved=unsavedItems();
 if(fresh.studioUpdates) fresh.studioUpdates=fresh.studioUpdates.filter(([old])=>!old || !unsaved.has(old.dataset.key));
 // A row edit usually leaves every control in place. Keep focus, drafts and scroll in the live tree.
 if(fresh.sameShell && fresh.studioUpdates && !clearsAwaitingSnapshot.size &&
    !fresh.querySelector('[data-closed-row]') && fresh.studioUpdates.every(([old,row])=>
     old && old!==tableView.openItem && !old.contains(document.activeElement) && old.dataset.ownerName===row.dataset.ownerName)){
  for(const [old,row] of fresh.studioUpdates) old.replaceWith(row);
  content.dataset.rowSearchVersion=fresh.dataset.rowSearchVersion;
  tableView.apply(false);
  loadDraftRows();
  return;
 }
 const field=listOwnsFocus() && content.contains(document.activeElement) ? document.activeElement : null;
 const focus=field?.id,start=field?.selectionStart,end=field?.selectionEnd;
 const direction=field?.selectionDirection;
 const picker=field?.matches('.list-value-picker input') ? field : null;
 const pickerText=picker?.value,pickerChoices=picker?.openChoicesState();
 const reviewLink=field?.matches('[data-list-item] :is([data-list-review-card],[data-list-linked-card])') ? reviewLinkPlace(field) : null;
 const topLink=field?.matches('[data-top-band] a') ? field.getAttribute('href') : null;
 const action=field?.matches('button[name="action"]') ? field.value : '';
 const copyCommand=field?.matches('.list-command [data-copy-code]');
 const focusedRow=action || copyCommand || field?.matches('.list-toggle,[data-wait-title],[data-wait-answer],[data-wait-open]') ? recordFromDetail(field) : null;
 const copyInDetail=copyCommand && recordDetails(focusedRow)?.contains(field);
 const openDetail=recordDetails(tableView.openItem);
 if(openDetail){
  rememberSequence(openDetail);
  openDetail.querySelector('[data-feedback-form]')?.retainDraft?.();
 }
 tableView.holdLog();
 const footer=content.querySelector('[data-list-counts-url]'),nextFooter=fresh.querySelector('[data-list-counts-url]');
 if(footer && nextFooter && !nextFooter.childNodes.length)
  nextFooter.replaceChildren(...footer.childNodes);
 for(const picture of content.querySelectorAll('img[data-keep-src]')){
  const next=fresh.querySelector('img[data-keep-src="'+CSS.escape(picture.dataset.keepSrc)+'"]');
  for(const name of ['src','srcset']) next?.setAttribute(name,picture.getAttribute(name));
 }
 restoreEvidenceDetails(fresh);
 logFolds.restore(fresh);
 // The rows that stop work now keep their own state across a Studio refresh.
 fresh.querySelector('[data-stops-now]')?.replaceWith(stops.section);
 const linked=tableView.linkedItem;
 const missingLink=linked && !rowIn(content,linked);
 const freshOwnersChanged=fresh.dataset.ownerLabels!==content.dataset.ownerLabels;
 // A changed open item needs a fresh list to restore its linked cards and review focus.
 const patch=fresh.studioUpdates?.every(([old])=>old && (old!==tableView.openItem ||
  !recordDetails(old)?.querySelector('[data-studio-change]>details[open],[data-list-review-card]'))) &&
  !fresh.querySelector('[data-closed-row]') &&
  fresh.dataset.closedVersion===content.dataset.closedVersion;
 const top=content.querySelector('.page-top'),nextTop=fresh.querySelector('.page-top');
 const controls=top.querySelector('[data-page-top-controls]');
 const tabScroll=controls.scrollTop;
 controls.replaceChildren(...nextTop.querySelector('[data-page-top-controls]').childNodes);
 picker?.blur();
 if(patch){
  patchStudioList(fresh);
  fresh=content;
 }else{
  keepUnsavedRows(fresh,unsaved);
  installStudioRows(fresh);
  keepClosedRows(fresh);
  for(const row of content.querySelectorAll('[data-list-item]')){
   const key=row.dataset.key;
   const hasWords=rowHasWords(row);
   if(!hasWords && !retainedRows.has(key)) continue;
   const next=rowIn(fresh,key);
   if(next && next.dataset.state!=='Closed'){
    retainedRows.delete(key);
    continue;
   }
   if(!hasWords) continue;
   // A closed card with draft controls takes the words.
   if(!next) studioTable(fresh).append(row);
   else if(!recordDetails(next).querySelector('[data-draft-controls]')) next.replaceWith(row);
   retainedRows.add(key);
  }
 }
 const linkedArrives=missingLink && rowIn(fresh,linked);
 const key=tableView.openItem?.dataset.key;
 const nextItem=key && rowIn(fresh,key);
''', WorkPreview(r''' if(nextItem?.dataset.itemType==='plan' && nextItem.dataset.state!=='Closed' && tableView.opened.has(key)){
  const previous=tableView.openItem.dataset;
  if(previous.keptShow){
   nextItem.dataset.keptShow=previous.keptShow;
   nextItem.dataset.keptMatch=previous.keptMatch;
  }
 }
'''), r''' if(nextItem && !recordDetails(nextItem).firstElementChild){
  const item=tableView.openItem;
  nextItem.dataset.detailRevision=item.dataset.detailRevision;
  if(recordDetails(item).querySelector('[data-list-item-content]'))
   nextItem.dataset.listCardVersion=item.dataset.listCardVersion;
 }
 if(nextItem) restoreLinkedChanges(recordDetails(nextItem),openLinkedChanges(recordDetails(tableView.openItem)));
 if(key && !nextItem) tableView.closeCard(key);
 const deferred=nextItem && nextItem===tableView.openItem ? studioQuestionUpdateIsPending(nextItem) :
  retainOpenStudioQuestion(tableView.openItem,nextItem);
 // Keep the caret open when the refresh first measures the new header.
 if(nextItem && recordIsOpen(tableView.openItem)) nextItem.querySelector('.list-toggle').setAttribute('aria-expanded','true');
 const links=!deferred && nextItem && !nextItem.dataset.listReviewVersion &&
  recordDetails(nextItem).querySelector('[data-list-review-links]');
 if(!patch){
  nextTop.replaceWith(top);
  pendingStudioRows.clear();studioQueue=[];
  content.replaceWith(fresh);content=fresh;
 }
 closedKeys=knownClosedRows(content);
 closedPending=pendingClosedRows(content);
 bindListControls(!patch || freshOwnersChanged);tableView.replace();
 restoreSequence(recordDetails(tableView.openItem));
 syncOpenForm();
 loadDraftRows();
 if(linkedArrives){
  tableView.followItemLink({inheritFilters:true,revealInView:true});
  if(tableView.openItem?.dataset.key===linked) tableView.releaseLink(linked);
 }
 if(tabScroll) controls.scrollTop=tabScroll;
 const clearingOverlay=activeListCard()?.item;
 const clearingKey=clearingOverlay?.dataset.key;
 const savedClears=clearsAwaitingSnapshot.difference(unsaved);
 const overlaySnapshot=savedClears.has(clearingKey) && rowIn(content,clearingKey);
 for(const key of savedClears){
  const detail=recordDetails(rowIn(content,key));
  const form=detail?.querySelector('[data-feedback-form][data-sending]');
  if(!form) continue;
  setCardSubmitting(form,false,detail);
''', WorkPreview(r'''  showRunningPlan(detail);
'''), r'''  form.syncRepair?.();
 }
 for(const key of savedClears) clearsAwaitingSnapshot.delete(key);
 if(overlaySnapshot && recordDetails(overlaySnapshot).firstElementChild){
  const view=activeListCard().view;
  view.presentItemRevision(clearingOverlay,overlaySnapshot.dataset.detailRevision,
   renderListDetail(overlaySnapshot.dataset.detailRevision,recordDetails(overlaySnapshot).innerHTML,{view}));
 }
 const openItem=tableView.openItem;
 if(links && openItem?.dataset.key===resolveListKey(content,key)) presentReviewLinks(openItem,links);
 tableView.restoreLog();
 const restored=field?.isConnected ? field : focus && document.getElementById(focus);
 if(restored){
  if(picker){
   restored.value=pickerText;
   restored.setSelectionRange(start,end,direction);
   restored.focusValuePicker(pickerChoices);
  }else{
   restored.focus({preventScroll:true});
   if(restored!==field && typeof restored.setSelectionRange==='function' && typeof start==='number' && typeof end==='number')
    restored.setSelectionRange(start,end,direction);
  }
 }
 if(reviewLink && !field?.isConnected) restoreReviewLink(reviewLink);
 if(topLink && !field.isConnected){
  const link=content.querySelector('[data-top-band] a[href="'+CSS.escape(topLink)+'"]');
  (link?.getClientRects().length ? link : content.querySelector('#list-search')).focus({preventScroll:true});
 }
 if(focusedRow && !field?.isConnected){
  const match=rowIn(content,focusedRow.dataset.key);
  const row=match && !match.hidden ? match : null;
  const scope=copyInDetail ? recordDetails(row) : row?.querySelector('[data-label="Next step"]');
  const button=copyCommand ? scope?.querySelector('.list-command [data-copy-code]') :
   action && recordDetails(row)?.querySelector('button[name="action"][value="'+CSS.escape(action)+'"]:enabled');
  (button || (row && visibleRowControl(row,field)) || content.querySelector('#list-search')).focus({preventScroll:true});
 }
 watchClosedRowsEnd();
}
const reviewDialog=document.querySelector('[data-list-review-dialog]');
const listOverlay=reviewDialog.querySelector('[data-list-linked-overlay]');
const reviewTitle=reviewDialog.querySelector('#list-review-title'),reviewClose=reviewDialog.querySelector('[data-close]');
const reviewPagePath=''' + json.dumps(review_page.PAGE_PATH) + r''';
const studioCardPath=''' + json.dumps(STUDIO_CARD_PATH) + r''';
const reviewMotion=createCardMotion(()=>content);
const listHost=window.frameElement?.matches('iframe[data-console-page="list"],iframe[data-console-page="studio"]')
 ? window.frameElement : null;
let activeDialogCard=null,restoreDialogHost,refreshingReview=false;
restoreAnswerFailures();
function activeListCard(){return activeDialogCard?.kind==='list' ? activeDialogCard : null;}
function activeReview(){return activeDialogCard?.kind==='review' ? activeDialogCard : null;}
const savedReviews=new Set(),returnedReviews=[];
const latestListRequests=new Map();
function showListReadFailure(notice,draft){
 if(!draft?.listRead || latestListRequests.get(draft.request.key)!==draft.request) return;
 showActionFailure(notice,draft.message);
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
// One history entry covers all links that replace the contents of this dialog.
let overlayURL='',returningFromOverlay=false,previousScrollMode;
function restoreScrollMode(){
 // The browser restores the saved scroll position after popstate.
 requestAnimationFrame(()=>{
  if(overlayURL || returningFromOverlay || !previousScrollMode) return;
  history.scrollRestoration=previousScrollMode;
  previousScrollMode=null;
 });
}
function pushOverlay(){
 if(overlayURL===location.href || returningFromOverlay || document.documentElement.hasAttribute('data-list-card-only')) return;
 applyPendingListSearch();
 previousScrollMode ??= history.scrollRestoration;
 history.scrollRestoration='manual';
 history.pushState(history.state,'');
 overlayURL=location.href;
}
function showListReviewDialog(){
 endAskBox();
 if(reviewDialog.open) return;
 pushOverlay();
 restoreDialogHost=fitReviewDialog();
 reviewDialog.showModal();
 syncReviewOpen();syncReviewFullscreen();
}
function closeListReviewDialog(){
 endAskBox();
 // An immediate replacement keeps the entry and its new frame navigation.
 if(overlayURL) queueMicrotask(()=>{
  if(reviewDialog.open || !overlayURL) return;
  const samePlace=location.href===overlayURL;
  overlayURL='';
  if(!samePlace) return restoreScrollMode();
  returningFromOverlay=true;
  history.back();
 });
 reviewDialog.close();
 restoreDialogHost();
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
   if(!activeReview() && listOwnsFocus() && document.activeElement===target){
    const link=visibleLink(findRow());
    if(link) focus(link);
   }
  });
 }
}
function reviewLinkFocus(link){
 const place=reviewLinkPlace(link);
 return {key:place.key,restore:reveal=>restoreReviewLink(place,reveal)};
}
function removeReviewOffer(card){
 card.offer?.remove();
 delete card.offer;
 const queued=returnedReviews.indexOf(card);
 if(queued!==-1) returnedReviews.splice(queued,1);
}
function offerReturnedReview(card){
 if(!activeDialogCard){showReviewCard(card);return;}
 returnedReviews.push(card);
 const notice=document.createElement('div'),open=document.createElement('button');
 notice.className='list-tag-notice';
 open.type='button';open.textContent='Open it';
 notice.append(card.title,open);
 card.offer=notice;
 reviewDialog.querySelector('[data-list-card-undo]').append(notice);
 open.addEventListener('click',()=>{
  const previous=activeReview();
  if(previous){
   previous.frame.hidden=true;
   returnedReviews.unshift(previous);
  }else if(activeListCard()){
   card.previousList={card:activeDialogCard,title:reviewTitle.textContent,scroll:listOverlay.scrollTop};
   listOverlay.hidden=true;
  }
  showReviewCard(card);
 });
}
function showReviewCard(card){
 removeReviewOffer(card);
 activeDialogCard=card;
 card.frame.hidden=false;
 card.scrollTop=scrollY;
 card.rowTop=visibleRecordRow(rowIn(content,card.returnFocus.key))?.getBoundingClientRect().top;
 reviewTitle.textContent=card.title;
 card.frame.reviewDraft?.reveal();
 reviewClose.disabled=card.frame.hasAttribute('data-saving');
 showListReviewDialog();
 if(card.frame.hasAttribute('data-focus-review-draft')){
  card.frame.removeAttribute('data-focus-review-draft');
  card.frame.contentDocument?.querySelector('[data-review-form] textarea[name="feedback"]')?.focus();
 }
}
function hideReviewCard(card){
 if(activeDialogCard!==card) return;
 card.frame.reviewDraft?.hide(reviewRefreshError);
 card.frame.hidden=true;
 finishDialogCard(card);
}
function reopenReturnedReview(){
 if(!activeDialogCard && returnedReviews.length) showReviewCard(returnedReviews.shift());
}
function listEditorOpen(scope=document){
 return Boolean(scope===document && activeDialogCard?.returnEditor ||
  scope.querySelector(':is([data-title-editor],[data-description-editor]):not([hidden])'));
}
function closeReviewCard(){
 const card=activeReview();
 if(!card || card.frame.hasAttribute('data-saving')) return;
 reviewMotion.finish();
 if(activeDialogCard!==card) return;
 removeReviewFrame(card);
 finishDialogCard(card);
 reviewClose.disabled=false;
 reopenReturnedReview();
}
function removeReviewFrame(card){
 card.frame.reviewDraft?.hide(reviewRefreshError);
 card.frame.reviewDraft?.release();
 card.frame.remove();
}
async function refreshSavedReview(){
 if(saving || refreshingReview || !savedReviews.size) return;
 const cards=[...savedReviews];
 refreshingReview=true;
 const version=listSaveVersion;
 await pageRefresh.refresh(true);
 if(cards.some(card=>rowIn(content,card.returnFocus.key)?.hasAttribute('data-list-review-version'))) await listCounts;
 refreshingReview=false;
 if(version!==listSaveVersion){
  void refreshSavedReview();
  return;
 }
 for(const card of cards){
  savedReviews.delete(card);
  if(card.frame.reviewDraft?.hasDraft()) continue;
  if(activeDialogCard===card)
   void reviewMotion.switchCard(card.frame,null,()=>{if(activeDialogCard===card) closeActiveDialogCard();});
  else card.frame.remove();
 }
 void refreshSavedReview();
}
if(listHost) new MutationObserver(()=>{
 if(!listHost.hidden) return;
 const review=activeReview();
 if(review && !review.frame.reviewDraft?.hasDraft()) closeReviewCard();
}).observe(listHost,{attributes:true,attributeFilter:['hidden']});
function closeActiveDialogCard(options){
 if(activeDialogCard?.kind==='list') closeListCard(options);
 else closeReviewCard();
}
function dismissItemWindow(){
 if(discardShownEdits(activeListCard()?.item)) tableView.apply(false);
 closeActiveDialogCard();
}
bindConsoleDialog(reviewDialog,dismissItemWindow);
reviewDialog.addEventListener('keydown',event=>{
 if(activeListCard() && event.key==='Escape' && !event.target.closest('[data-title-editor],[data-description-editor]')){
  if(reviewDialog.querySelector('.schedule-dialog[open],[data-schedule-picker] :popover-open,:is([data-repeat]:open)')) return;
  event.preventDefault();
  dismissItemWindow();
 }
},true);

function clearListOverlay(){
 listOverlay.hidden=true;
 listOverlay.replaceChildren();
}

function closeListCard({resume=true}={}){
 const card=activeListCard();
 if(!card) return;
 clearListOverlay();
 finishDialogCard(card);
 if(resume && !activeDialogCard){
  reopenReturnedReview();
  refreshAfterListSave(false);
 }
}

function finishDialogCard(card){
 if(card.previousList){
  const previous=card.previousList;
  delete card.previousList;
  activeDialogCard=previous.card;
  reviewTitle.textContent=previous.title;
  reviewClose.disabled=false;
  listOverlay.hidden=false;
  markSavedAnswers([previous.card.item]);
  drawItemDraft(previous.card.item);
  listOverlay.scrollTop=previous.scroll;
  placeListNotices();
  return;
 }
 const editor=card.returnEditor;
 if(editor){
  card.returnEditor=null;
  restoreDialogEditor(editor);
  return;
 }
 activeDialogCard=null;
 closeListReviewDialog();
 placeListNotices();
 if(card.kind==='list'){
  scrollTo({top:card.scrollTop,behavior:'instant'});
  card.returnFocus.restore();
 }else if(!listHost?.hidden && document.visibilityState==='visible'){
  const currentTop=visibleRecordRow(rowIn(content,card.returnFocus.key))?.getBoundingClientRect().top;
  const top=currentTop===undefined || card.rowTop===undefined ? card.scrollTop : scrollY+currentTop-card.rowTop;
  scrollTo({top,behavior:'instant'});
  card.returnFocus.restore(true);
 }
}

function descriptionEditor(item){
 return recordDetails(item)?.querySelector('[data-description-editor]:not([hidden])');
}
function descriptionFocus(editor){
 return {key:recordFromDetail(editor).dataset.key,restore:()=>editor.elements.description.focus({preventScroll:true})};
}
function dialogEditorToRestore(card){
 if(card?.returnEditor) return card.returnEditor;
 const editor=descriptionEditor(card?.item);
 return editor ? {card,editor,nodes:[...listOverlay.childNodes],scrollTop:listOverlay.scrollTop,
  title:reviewTitle.textContent} : null;
}
function restoreDialogEditor({card,editor,nodes,scrollTop,title}){
 activeDialogCard=card;
 listOverlay.hidden=false;
 listOverlay.replaceChildren(...nodes);
 for(const change of listOverlay.querySelectorAll('[data-studio-change]')){
  const key=change.dataset.studioChange,failure=changeFailures.get(key);
  linkedChangeLoads.get(change)?.showFailure(failure);
  if(failure && change.dataset.changeSaving && !pendingChangeVerdicts.has(key))
   setChangeSaving(change,false).syncSendLabels?.();
 }
 markSavedAnswers([card.item]);
 drawItemDraft(card.item);
 listOverlay.scrollTop=scrollTop;
 reviewTitle.textContent=title;
 reviewClose.disabled=false;
 const focus=descriptionFocus(editor).restore;
 if(listHost?.hidden){
  // Console selects the tab after it applies the link.
  queueMicrotask(()=>{if(activeDialogCard===card && !listHost.hidden) focus();});
 }else focus();
 placeListNotices();
}

const linkedListDetails=new WeakMap();
function listOverlayView(item,source){
 let request,actionMessage='',refusal;
 const showInList=()=>{
  const row=rowIn(content,item.dataset.key);
  // A newer action on the item owns the row.
  if(!row || !request || latestListRequests.get(item.dataset.key)!==request) return;
  copyRowFields(item,row,itemStateFields);
  tableView.applyAction();
 };
 const current=()=>activeListCard()?.item===item;
 const notice=message=>{
  actionMessage=message;
  refusal=undefined;
  const detail=recordDetails(item);
  const status=detail.querySelector('[data-feedback-form] [data-send-status]') ?? actionNoticeStatus(item);
  if(status) showActionFailure(status,message);
 };
 const update=change=>{
  change(item,recordDetails(item));
  showDescriptionAvailability(item);
  nameOverlayFields(item);
 };
 return {
  get openItem(){return current() ? item : null;},
  openSession:item,
  retainLoadedDetail:(version,text)=>linkedListDetails.set(source,{version,text}),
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
  // The rows can show an old reason of the item.
  startAction:(_item,{redraw=true}={})=>{
   notice('');
   const submission=tableView.startAction(rowIn(content,item.dataset.key) ?? item,{redraw:false});
   if(redraw) showInList();
   return submission;
  },
  showActionResult:(_item,_submission,_label,result)=>{
   if(!current()) return;
   notice(result.message);
   if(result.action) refusal=result;
  },
  clearSavedPressNotice:action=>{
   if(refusal?.action!==action) return;
   refusal.onSaved?.();
   notice('');
  },
  savedItemError:()=>notice('Saved; the item could not refresh.'),
  closeCard:()=>{if(current()) closeListCard();},
  applyAction:showInList,
  releaseLink:()=>{},
  openCard:()=>{},
  startDeliveryWindow:()=>{},
  deliveryRequest:()=>null,
  settled:()=>Promise.resolve(),
  rowSettled:()=>Promise.resolve(),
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
 const query=new URLSearchParams({item:key,reveal:'1'});
 const response=await fetch(actionPath+'?'+query,{cache:'no-store',signal});
 if(response.status===404) return null;
 if(!response.ok) throw new Error('The List item is unavailable.');
 const text=await readCompleteDetail(response,'The List item is unavailable.');
 const page=new DOMParser().parseFromString(text,'text/html');
 const list=page.querySelector('[data-list]');
 if(!list) throw new Error('The page has no list.');
 decodeListKeys(list);
 return rowIn(list,key);
}

// The question box is the item dialog with only the words and the question button of the item.
let askBox=null;
function startAskBox({link,question}){
 const row=link.closest('.wait-item,[data-action]') ?? link;
 const {left,bottom}=link.getBoundingClientRect(),{top}=row.getBoundingClientRect();
 // The heading names the item, because the box covers other rows.
 reviewTitle.textContent=row.querySelector('h2')?.textContent.trim() || reviewTitle.textContent;
 askBox={left,top,bottom,question,form:null,words:null,observer:new MutationObserver(drawAskBox)};
 reviewDialog.dataset.askBox='loading';
 reviewClose.textContent='Cancel';
 askBox.observer.observe(listOverlay,{childList:true,subtree:true,attributes:true,attributeFilter:['data-loaded']});
 placeAskBox();
}
function placeAskBox(){
 const place=(start,size,space)=>Math.max(12,Math.min(start,space-size-12))+'px';
 reviewDialog.style.left=place(askBox.left,reviewDialog.offsetWidth,innerWidth);
 const height=reviewDialog.offsetHeight,below=askBox.bottom+8,above=askBox.top-height-8;
 // The box opens above its row if the space below the link is too small.
 reviewDialog.style.top=place(below+height+12>innerHeight && above>=12 ? above : below,height,innerHeight);
}
function askForm(detail,question){
 const asks=form=>form?.querySelector('button[value="question"]') ? form : null;
 const card=question ? detail.querySelector('[data-studio-question-card="'+CSS.escape(question)+'"]') : null;
 // The card of the question has its own form. Wait for it.
 if(card?.dataset.loaded==='loading') return null;
 return asks(card?.querySelector('[data-review-form]')) ?? asks(detail.querySelector('[data-feedback-form]')) ??
  asks([...detail.querySelectorAll('[data-studio-question-card] [data-review-form]')].find(asks));
}
function drawAskBox(){
 if(!askBox || askBox.form?.isConnected) return;
 const item=activeListCard()?.item;
 if(!item) return;
 const detail=recordDetails(item),form=askForm(detail,askBox.question);
 if(!form){
  if(detail.querySelector('[data-list-loading]:not(.record-row-status),[data-loaded="loading"]')) return;
  // Without a question form, the item shows in full.
  moveAskWords(detail.querySelector('[data-feedback-form] textarea[name="words"]'));
  endAskBox();
  return;
 }
 const words=form.elements.words ?? form.elements.feedback;
 moveAskWords(words);
 askBox.form=form;
 askBox.words=words;
 const editor=form.querySelector('[data-refusal-editor]');
 if(editor) editor.hidden=false;
 const status=form.querySelector('[data-send-status]') ?? form.closest('[data-studio-question-card]')?.querySelector('[data-send-status]');
 for(const part of [words,form.querySelector('button[value="question"]'),status]) part?.setAttribute('data-ask-keep','');
 reviewDialog.dataset.askBox='ready';
 placeAskBox();
 words.focus({preventScroll:true});
}
/** Put the words and the cursor of a replaced form in the field of the current detail. */
function moveAskWords(field){
 const old=askBox.words;
 if(!old || !field) return;
 // A different form can have its own words, and they stay first. It can also have the old words as a draft.
 let value=field.name===old.name ? old.value : field.value;
 if(!value.includes(old.value)) value+=(value.trim() ? '\n\n' : '')+old.value;
 if(field.value!==value){
  field.value=value;
  field.dispatchEvent(new Event('input',{bubbles:true}));
 }
 const start=value.lastIndexOf(old.value);
 field.setSelectionRange(start+old.selectionStart,start+old.selectionEnd);
}
function endAskBox(){
 if(!askBox) return;
 askBox.observer.disconnect();
 askBox=null;
 delete reviewDialog.dataset.askBox;
 reviewDialog.style.left=reviewDialog.style.top='';
 for(const part of listOverlay.querySelectorAll('[data-ask-keep]')) part.removeAttribute('data-ask-keep');
 reviewClose.textContent='Close';
}
/** Move the focus from a question that left to its item, or to the next item. */
function focusAfterAsk(key){
 const active=document.activeElement;
 if(!listOwnsFocus() || activeDialogCard || active!==document.body && active.getClientRects().length) return;
 const row=rowIn(content,key);
 if(row && !row.hidden) visibleRowControl(row)?.focus({preventScroll:true});
 else focusAfterQuestion(row);
}
/** Wait until the batches load this row, or until all rows are loaded. */
async function loadedListRow(key,wanted){
 while(wanted()){
  const row=rowIn(content,key);
  if(row || !pendingStudioRows.size) return row;
  await new Promise(resolve=>setTimeout(resolve,50));
 }
 return null;
}
async function showListCard(key,label,returnFocus,{readMissing=false,answer,ask}={}){
 const previous=activeDialogCard,previousReview=activeReview();
 if(previousReview?.frame.hasAttribute('data-saving')) return;
 const removePreviousReview=()=>{
  if(!previousReview) return;
  reviewMotion.finish();
  removeReviewFrame(previousReview);
 };
 const returnEditor=dialogEditorToRestore(previous);
 if(returnEditor?.card.item.dataset.key===resolveListKey(content,key)){
  if(previous!==returnEditor.card){
   restoreDialogEditor(returnEditor);
   removePreviousReview();
  }
  return;
 }
 let source=rowIn(content,key);
 if(!previous) pageRefresh.abandon();
 const card={kind:'list',returnFocus:previous?.returnFocus ?? returnFocus,returnEditor,
  scrollTop:previous?.scrollTop ?? scrollY,item:null,view:null};
 activeDialogCard=card;
 removePreviousReview();
 listOverlay.hidden=false;
 listOverlay.replaceChildren();
 listOverlay.scrollTop=0;
 reviewTitle.textContent=label;
 reviewClose.disabled=false;
 showListReviewDialog();
 if(ask) startAskBox(ask);
 reviewClose.focus({preventScroll:true});
 const readItem=readMissing || closedKeys.has(resolveListKey(content,key));
 if(!source && (readItem || pendingStudioRows.size)){
  const status=document.createElement('p');
  status.role='status';
  status.textContent='Loading the item…';
  listOverlay.append(status);
  const current=()=>activeDialogCard===card && status.isConnected;
  // The next batch reads the row of this item first.
  card.waitsFor=resolveListKey(content,key);
  source=await (readItem ? readUntilLoaded(()=>readListRow(key),current) : loadedListRow(key,current));
  if(!current()) return;
  status.remove();
 }
 if(source){
  const item=source.cloneNode(true),detail=recordDetails(item);
  delete item.dataset.sendHeld;
  const openDetails=source.openDetails;
  if(openDetails) detail.replaceChildren(...[...openDetails.childNodes].map(node=>node.cloneNode(true)));
  // placeListNotices moves each current failure to the dialog.
  for(const line of item.querySelectorAll('.go-failure')) line.remove();
  // The buttons of a copied picture do nothing. The form draws its saved pictures again.
  document.restorePastedImagePreviews?.(detail);
  // Only the row keeps the words of its open add box.
  closeSequencePicker(detail);
  // The dialog adds its own line for a saved answer.
  for(const line of detail.querySelectorAll('[data-saved-text]')) line.remove();
  if(!detail.querySelector('[data-list-item-content]')){
   const cached=linkedListDetails.get(source);
   detail.innerHTML=cached && cached.version===source.dataset.listCardVersion ? cached.text : '';
  }
  const questions=detail.querySelectorAll('[data-studio-question-card]');
  for(const question of questions) if(question.dataset.loaded==='loading') delete question.dataset.loaded;
  item.hidden=false;
  mountTitleControls(item);
  resetTitleEditor(item.querySelector('[data-title-editor]'));
  nameOverlayFields(item);
  openRecordOverlay(item,dismissItemWindow);
  const table=document.createElement('table');
  table.setAttribute('aria-label',label);
  table.append(source.closest('table').querySelector('colgroup').cloneNode(true),item);
  for(const name of ['--list-owner-width','--list-log-max-height'])
   listOverlay.style.setProperty(name,content.style.getPropertyValue(name));
  listOverlay.append(table);
  card.item=item;
  card.view=listOverlayView(item,source);
  if(answer!==undefined) item.dataset.focusAnswer=answer;
  mountOpenTagEditor(item);
  installListDetail(item,card.view);
  loadClosedReviews();
  showDescriptionAvailability(item);
  for(const question of questions){
   const form=question.querySelector('[data-review-form]');
   if(question.dataset.loaded==='ready' && form) bindStudioQuestion(item,question,form,card.view);
  }
  drawAskBox();
 }else{
  endAskBox();
  const notice=document.createElement('p');
  notice.role='status';
  const number=key.match(/\/L([1-9]\d*)$/)?.[1];
  notice.textContent=number ? 'Item #'+number+' is not on the List' : 'The List item is unavailable.';
  listOverlay.append(notice);
 }
 placeListNotices();
}
function studioReviewCard(link,row){
 const marked=link.hasAttribute('data-list-review-card');
 if((!marked && !row.dataset.listReviewKeys) || !URL.canParse(link.href)) return;
 let url=new URL(link.href);
 if(url.origin!==location.origin) return;
 const page=url.searchParams.get('page');
 if(!marked && (page==='review' || page==='studio') &&
    /^\/console(?:\/(?:console\.html|index\.html)?)?$/.test(url.pathname)){
  const place=url.searchParams.get('at.'+page);
  if(!place || !URL.canParse(place,url)) return;
  url=new URL(place,url);
 }
 if(url.origin!==location.origin || (url.pathname!==studioCardPath &&
    url.pathname.replace(/\.html$/,'')!==reviewPagePath.replace(/\.html$/,''))) return;
 const fragment=new URLSearchParams(url.hash.slice(1));
 const key=url.searchParams.get('jump') || url.searchParams.get('item') || url.searchParams.get('body') ||
    fragment.get('jump') || fragment.get('item');
 if(!key || (!marked && !JSON.parse(row.dataset.listReviewKeys).includes(key))) return;
 const query=new URLSearchParams({body:key});
 const copy=url.searchParams.get('list-copy');
 if(copy) query.set('list-copy',copy);
 if(row.dataset.key && (copy || !marked)) query.set('list-item',row.dataset.key);
 return new URL(studioCardPath+'?'+query,location.href).href;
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
 if(!item?.dataset.titleRequest) return;
 const cell=item.querySelector('[data-label="Item"]');
 if(cell.querySelector('[data-title-controls]')) return;
 const template=document.querySelector('[data-list-title-template]');
 const controls=template.content.firstElementChild.cloneNode(true);
 const pencil=controls.querySelector('[data-edit-title]'),form=controls.querySelector('[data-title-editor]');
 pencil.id=item.querySelector('.list-toggle').id.replace(/^list-toggle-/,'edit-title-');
 form.dataset.request=item.dataset.titleRequest;
 form.dataset.token=item.dataset.titleToken;
 form.dataset.changeRead=item.dataset.changeRead ?? '';
 const title=cell.querySelector('strong');
 title.before(controls);
 controls.querySelector('[data-title-line]').prepend(title);
 setTitleText(title,title.textContent);
 if(failedTitles.has(item.dataset.key)) showTitleEditor(pencil);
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
 if(focus) discardEdit(failedTitles,recordFromDetail(form).dataset.key);
 form.removeAttribute('data-send-pending');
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
function syncEditorSave(field){
 field.form.querySelector('button[type=submit]').disabled=!field.value.trim();
}
document.addEventListener('input',event=>{
 if(event.target.matches?.('[data-title-editor] input,[data-description-editor] textarea')) syncEditorSave(event.target);
});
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
 const failed=failedTitles.get(item.dataset.key);
 input.value=failed?.draft ?? line.querySelector('strong').textContent;
 syncEditorSave(input);
 if(failed){
  form.nextElementSibling.textContent=failed.message;
  form.nextElementSibling.hidden=false;
  input.oninput=()=>updateEdit(failed,input.value);
 }
 line.hidden=true;
 form.hidden=false;
 reachTitleEditor(form);
 pageRefresh.abandon();
 // The cursor starts after the title with no selection, so the first drag in the box selects text.
 input.focus({preventScroll:true});
 input.setSelectionRange(input.value.length,input.value.length);
}
function showListTitle(key,title,titleSort){
 const row=rowIn(content,key),overlay=activeListCard()?.item;
 keepRowBelowHeader(()=>{
  for(const item of [row,overlay?.dataset.key===key ? overlay : null]){
   if(!item) continue;
   setTitleText(item.querySelector('[data-label="Item"] strong'),title);
   for(const button of item.querySelectorAll('[data-wait-title]')) button.textContent=title;
   item.dataset.title=normalizeWords(title);
   if(listSearchQuery) markListItem(item);
   const sort=JSON.parse(item.dataset.sortValues);
   sort[4]=titleSort;item.dataset.sortValues=JSON.stringify(sort);
  }
  if(overlay?.dataset.key===key) reviewTitle.textContent='#'+overlay.dataset.number+' '+title;
 });
}
async function saveListTitle(key,signed,before,title,{undo=false}={}){
 if(titleSaves.has(key)) return null;
 const {item,view}=activeListCard() ?? {};
 const [keeper,id]=key.split('/');
 const body=new URLSearchParams({keeper,id,request:freshListRequest(signed.request),token:signed.token,
  action:'edit-title',words:JSON.stringify([before,title]),until:''});
 if(!undo) body.set('change_read',signed.change_read);
 titleSaves.add(key);
 startListSave();
 const answer=undo ? null : readEditedAnswer(key);
 let saved=false,applied=true,result;
 try{
  result=await postListEdit(body,'The title could not be saved.',{hasWords:!undo && Boolean(title.trim()),refused:reason=>
   item?.dataset.key===key ? refreshRefusedListOverlay(item,view,{reason}) : undefined});
  if(result.applied===false){
   saved=true;applied=false;
   if(item?.dataset.key===key && view!==tableView) await refreshRefusedListOverlay(item,view);
   return null;
  }
  if(result.detail_unavailable){
   result.title=title;
   result.title_sort=normalizeWords(title);
  }
  if(typeof result.title!=='string' || typeof result.title_sort!=='string')
   throw new Error('The saved title could not be read.');
  saved=true;
  clearSavedNotice(key,'edit-title');
  showListTitle(key,result.title,result.title_sort);
  return result.title;
 }finally{
  titleSaves.delete(key);
  answer?.end(saved && applied,result);
  saving--;
  refreshAfterListSave(saved);
 }
}
async function submitTitleEditor(form){
 const item=recordFromDetail(form),key=item.dataset.key,input=form.elements.title;
 const before=item.querySelector('[data-label="Item"] strong').textContent,title=input.value.trim();
 if(form.hidden || titleSaves.has(key) || !recordIsOpen(item)) return;
 const error=form.nextElementSibling;
 if(!title){error.textContent='Enter a title.';error.hidden=false;input.focus();return;}
 if(before===title){resetTitleEditor(form,true);refreshAfterListSave(false);return;}
 error.hidden=true;
 discardEdit(failedTitles,key);
 const draft=input.value;
 const sort=JSON.parse(item.dataset.sortValues)[4];
 form.setAttribute('data-send-pending','');
 form.previousElementSibling.hidden=false;
 showListTitle(key,title,normalizeWords(title));
 try{
  const beforeSort=JSON.parse(item.dataset.sortValues)[4];
  const saved=await saveListTitle(key,{change_read:form.dataset.changeRead,...editRequest(key,form.dataset)},before,title);
  resetTitleEditor(form,document.activeElement===document.body || form.contains(document.activeElement));
  tableView.apply();
  if(saved===title) offerListUndo({key,fixed:true,text:'Title changed.',ariaLabel:'Undo title change',
   restore:async()=>{
    const row=rowIn(content,key);
    if(!row || titleSaves.has(key) || row.querySelector('[data-label="Item"] strong').textContent!==title) return false;
    const savedSort=JSON.parse(row.dataset.sortValues)[4];
    showListTitle(key,before,beforeSort);
    tableView.apply();
    try{
     const restored=await saveListTitle(key,form.dataset,title,before,{undo:true});
     return restored===before;
    }catch(error){
     showListTitle(key,title,savedSort);
     if(error.refusalId){
      const label='Item '+row.dataset.number;
      tableView.showActionResult(row,undefined,label,{kind:'failure',action:'edit-title',
       message:error.message,hiddenMessage:label+': '+error.message});
      saveOutbox.refusalShown(error.refusalId);
     }
     return false;
    }finally{tableView.apply();}
   },failure:'Could not restore the title.'});
 }catch(reason){
  const current=activeListCard()?.item?.dataset.key===key ? activeListCard().item : rowIn(content,key);
  if(current?.querySelector('[data-label="Item"] strong')?.textContent===title) showListTitle(key,before,sort);
  failedTitles.set(key,{id:reason.refusalId,draft,message:reason.message});
  saveOutbox.updateEdit(reason.refusalId,draft);
  form.removeAttribute('data-send-pending');
  const pencil=current?.querySelector('[data-edit-title]');
  if(pencil && recordIsOpen(current)) showTitleEditor(pencil);
 }
}
document.addEventListener('submit',event=>{
 if(!event.target.matches('[data-title-editor]')) return;
 event.preventDefault();
 if(!hiddenListControl(event.target)) void submitTitleEditor(event.target);
});
function placeWorkItemMenu(panel,previousBottom){
 const button=panel.previousElementSibling.getBoundingClientRect();
 const {clientWidth:width,clientHeight:height}=document.documentElement;
 const gap=6,edge=8;
 panel.style.maxHeight='';
 const {width:menuWidth,height:menuHeight}=panel.getBoundingClientRect();
 const table=panel.closest('.list-table').getBoundingClientRect();
 let leftEdge=Math.max(edge,table.left+edge),rightEdge=Math.min(width,table.right)-edge;
 if(rightEdge-leftEdge<menuWidth){leftEdge=edge;rightEdge=width-edge;}
 const rightAligned=button.right-menuWidth;
 const left=rightAligned>=leftEdge ? rightAligned : button.left;
 const above=Math.min(height-edge,button.top-gap)-edge;
 const below=height-edge-Math.max(edge,button.bottom+gap);
 const openAbove=above>=menuHeight || above>=below;
 panel.style.maxHeight=Math.max(0,openAbove ? above : below)+'px';
 panel.style.left=Math.max(leftEdge,Math.min(left,rightEdge-menuWidth))+'px';
 // Keep the lower edge in place when Task expands the menu above its button.
 const bottom=previousBottom<=button.top && previousBottom>=panel.offsetHeight+edge ? previousBottom : edge+above;
 panel.style.top=(openAbove ? bottom-panel.offsetHeight : height-edge-below)+'px';
}
function setWorkItemMenu(menu,open){
 const toggle=menu.querySelector('[data-work-item-toggle]');
 const panel=menu.querySelector('[role=menu]');
 toggle.setAttribute('aria-expanded',String(open));
 if(open){
  panel.hidden=false;
  panel.showPopover();
  placeWorkItemMenu(panel);
 }else{
  panel.picker?.showAssigneeChoices(false);
  panel.hidePopover();
  panel.hidden=true;
  panel.querySelector('[data-task-choice]')?.setAttribute('aria-expanded','false');
  const assignment=panel.querySelector('[data-task-assignment]');
  if(assignment) assignment.hidden=true;
 }
}
function moveOpenWorkItemMenu(event){
 const panel=document.querySelector('[data-work-item-menu]>:popover-open');
 if(panel && event.target!==panel) placeWorkItemMenu(panel);
}
document.addEventListener('scroll',moveOpenWorkItemMenu,true);
window.addEventListener('resize',moveOpenWorkItemMenu);
document.addEventListener('click',event=>{
 const target=event.target instanceof Element ? event.target : null;
 const task=target?.closest('[data-task-choice]');
 if(task){
  const panel=task.closest('[role=menu]'),box=panel.querySelector('[data-task-assignment]');
  if(!window.bindTaskAssignment){
   box.textContent='No producers are available.';
  }else panel.picker ??= window.bindTaskAssignment(panel,JSON.parse(box.dataset.routing));
  const bottom=panel.getBoundingClientRect().bottom;
  task.setAttribute('aria-expanded','true');
  box.hidden=false;
  placeWorkItemMenu(panel,bottom);
  panel.scrollTop=panel.scrollHeight;
  return;
 }
 if(target?.closest('[data-task-assignment]') && !target.closest('button[type=submit]')) return;
 const toggle=target?.closest('[data-work-item-toggle]');
 for(const menu of document.querySelectorAll('[data-work-item-menu]'))
  if(!toggle || !menu.contains(toggle)) setWorkItemMenu(menu,false);
 if(toggle){
  const menu=toggle.closest('[data-work-item-menu]');
  setWorkItemMenu(menu,toggle.getAttribute('aria-expanded')!=='true');
 }
});
document.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || !(event.target instanceof Element)) return;
 const menu=event.target.closest('[data-work-item-menu]');
 if(!menu?.querySelector(':scope > :popover-open')) return;
 event.preventDefault();
 event.stopPropagation();
 const panel=menu.querySelector('[role=menu]');
 if(panel.querySelector('[data-assignees]:not([hidden])')){
  panel.picker.closeAssigneeChoices();
  return;
 }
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
function showDescriptionAvailability(item){
 const editor=activeListCard()?.returnEditor;
 const notice=recordDetails(item)?.querySelector('[data-description-held]');
 if(!notice || !editor) return;
 const number=editor.card.item.dataset.number;
 notice.textContent='Item #'+number+' has an open Description editor. Close this card to return to it.';
 notice.hidden=false;
 notice.closest('[data-description]').querySelector('[data-edit-description]').disabled=true;
}
function updateEdit(edit,words){
 edit.draft=words;
 if(edit.id) saveOutbox.updateEdit(edit.id,words);
}
function discardEdit(edits,key){
 saveOutbox.refusalShown(edits.get(key)?.id);
 edits.delete(key);
}
function closedEditMessage(key){
 return [failedTitles.get(key),failedDescriptions.get(key)].filter(Boolean)
  .map(edit=>edit.message+' You wrote: “'+edit.draft+'”').join(' ');
}
// Only an explicit close can dismiss the exact text that this item shows.
function discardShownEdits(item){
 if(!item || item.dataset.state!=='Closed' && !closedKeys.has(item.dataset.key)) return false;
 const key=item.dataset.key,message=closedEditMessage(key),status=actionNoticeStatus(item);
 if(!message || status?.textContent!==message || !status.getClientRects().length) return false;
 // Another window can change either draft while this status line stays open.
 for(const edit of [failedTitles.get(key),failedDescriptions.get(key)]){
  if(edit?.id && !saveOutbox.editMatches(edit.id,edit.draft)) return false;
 }
 discardEdit(failedTitles,key);
 discardEdit(failedDescriptions,key);
 for(const copy of studioCopies(key)){
  const line=actionNoticeStatus(copy);
  if(line?.textContent===message) showActionFailure(line);
 }
 queueMicrotask(releaseDraftRows);
 return true;
}
function restoreEditors(item){
 const key=item.dataset.key,detail=recordDetails(item);
 if(item.dataset.state==='Closed' || closedKeys.has(key)){
  const message=closedEditMessage(key),status=actionNoticeStatus(item);
  if(status && message) showActionFailure(status,message);
  return;
 }
 const title=item.querySelector('[data-edit-title]'),description=detail?.querySelector('[data-edit-description]');
 if(failedTitles.has(key) && title && item.querySelector('[data-title-editor]')?.hidden) showTitleEditor(title);
 if(failedDescriptions.has(key) && description && !description.hidden) showDescriptionEditor(description);
}
function showDescriptionEditor(button){
 if(activeDialogCard?.returnEditor || descriptionSaves.has(recordFromDetail(button).dataset.key)) return;
 const section=button.closest('[data-description]'),form=section.querySelector('[data-description-editor]');
 const failed=failedDescriptions.get(recordFromDetail(button).dataset.key);
 form.elements.description.value=failed?.draft ?? section.dataset.description;
 if(failed){
  const error=section.querySelector('[data-description-error]');
  error.textContent=failed.message;
  error.hidden=false;
  form.elements.description.oninput=()=>updateEdit(failed,form.elements.description.value);
 }
 syncEditorSave(form.elements.description);
 section.querySelector('[data-description-text]').hidden=true;
 button.hidden=true;form.hidden=false;
 form.elements.description.focus();
}
function resetDescriptionEditor(form,focus=false){
 if(!form || form.hidden) return;
 const section=form.closest('[data-description]'),button=section.querySelector('[data-edit-description]');
 if(focus) discardEdit(failedDescriptions,recordFromDetail(form).dataset.key);
 form.hidden=true;button.hidden=false;
 section.querySelector('[data-description-text]').hidden=false;
 section.querySelector('[data-description-error]').hidden=true;
 if(focus) button.focus({preventScroll:true});
}
async function submitDescriptionEditor(form){
 const section=form.closest('[data-description]'),item=recordFromDetail(form),key=item.dataset.key;
 const error=section.querySelector('[data-description-error]'),input=form.elements.description;
 const before=section.dataset.description,words=input.value.trim();
 if(form.hidden || descriptionSaves.has(key) || !recordIsOpen(item)) return;
 if(!words){error.textContent='Enter a description.';error.hidden=false;input.focus();return;}
 if(words===before){resetDescriptionEditor(form,true);refreshAfterListSave(false);return;}
 error.hidden=true;
 const text=section.querySelector('[data-description-text]');
 const previous=[...text.childNodes];
 resetDescriptionEditor(form,true);
 text.textContent=words;
 descriptionSaves.add(key);
 startListSave();
 const signed=editRequest(key,form.dataset),answer=readEditedAnswer(key);
 let saved=false,applied=true,result;
 try{
  const [keeper,id]=key.split('/');
  const body=new URLSearchParams({...signed,keeper,id,request:freshListRequest(signed.request),
   action:'edit-description',words:JSON.stringify([before,words]),until:''});
  result=await postListEdit(body,'The description could not be saved.',{hasWords:Boolean(words.trim())});
  if(result.applied===false){
   saved=true;applied=false;
   text.replaceChildren(...previous);
   const card=activeListCard();
   if(card?.item===item && card.view!==tableView) await refreshRefusedListOverlay(item,card.view);
   return;
  }
  if(result.detail_unavailable){
   saved=true;
   section.dataset.description=words;
   const field=await readSavedField(key,body.get('request'),'[data-description-text]');
   if(field) text.replaceChildren(...field.childNodes);
   else{error.textContent=savedRefreshMessage;error.hidden=false;}
   return;
  }
  if(typeof result.description!=='string' || typeof result.description_html!=='string')
   throw new Error('The saved description could not be read.');
  saved=true;
  section.dataset.description=result.description;
  text.innerHTML=result.description_html;
  if(listSearchQuery) markListItem(item);
 }catch(reason){
  const failed={id:reason.refusalId,draft:input.value,message:reason.message};
  failedDescriptions.set(key,failed);
  saveOutbox.updateEdit(failed.id,failed.draft);
  input.oninput=()=>updateEdit(failed,input.value);
  text.replaceChildren(...previous);
  text.hidden=true;
  section.querySelector('[data-edit-description]').hidden=true;
  form.hidden=false;
  error.textContent=reason.message;error.hidden=false;
 }finally{
  descriptionSaves.delete(key);
  answer.end(saved && applied,result);
  saving--;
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

async function postListAction(body,options){
 const response=await heldFetch(actionPath,{method:'POST',body,allowUndo:false,
  itemName:listItemName(body.get('keeper')+'/'+body.get('id')),requestTimeoutSeconds:listRequestSeconds(),...options});
 return {response,result:await response.json().catch(()=>{throw new Error(reviewUnreadableSave);})};
}
async function postListEdit(body,failure,{refused,hasWords=false}={}){
 let refusalId;
 const {response,result}=await postListAction(body,{buttonName:'Save',hasWords,onRequestId:id=>{refusalId=id;}});
 if(!response.ok){
  const reason=result.reason || failure;
  await refused?.(reason);
  throw Object.assign(new Error(reason),{refusalId});
 }
 return result;
}
const pendingPictureDeletes=new Map();
function itemLinksBox(root){return root.querySelector('.item-links:not([data-linked-items])');}
function setPictureRow(row,hidden,message=''){
 row.hidden=hidden;
 const box=row.closest('.item-links');
 box.hidden=!message && !row.parentElement.querySelector(':scope>li:not([hidden])');
 showActionFailure(box.querySelector('.action-failure'),message);
}
function hidePendingPictureRows(root){
 for(const row of root.querySelectorAll('[data-list-picture]')){
  const pending=pendingPictureDeletes.get(row.dataset.listPicture);
  if(pending) setPictureRow(row,!pending.restoring,pending.reason);
 }
}
function setPictureRows(picture,hidden,message=''){
 const rows=document.querySelectorAll('[data-list-picture="'+CSS.escape(picture)+'"]');
 for(const row of rows) setPictureRow(row,hidden,message);
 return rows;
}
function deleteListPicture(button){
 const key=recordFromDetail(button)?.dataset.key;
 const row=button.closest('[data-list-picture]'),picture=row.dataset.listPicture;
 if(!key || pendingPictureDeletes.has(picture)) return;
 const [keeper,id]=key.split('/');
 const signed=editRequest(key,row.parentElement.dataset);
 const body=new URLSearchParams({...signed,keeper,id,request:freshListRequest(signed.request),
  action:'delete-picture',words:picture,until:''});
 void finishPictureDelete(key,picture,onUndo=>heldFetch(actionPath,{onUndo,method:'POST',body,
  itemName:listItemName(key),buttonName:button.getAttribute('aria-label') || button.textContent.trim(),hasWords:false,headers:{'X-Undo-Hold':'picture-delete'},requestTimeoutSeconds:listRequestSeconds(),
  releaseOnPageHide:false,undoText:seconds=>{
   const remaining=Math.ceil(seconds);
   return `Picture deleted. ${remaining} second${remaining===1 ? '' : 's'} left.`;
  }},null),button);
}
function restorePictureDeletes(){
 if(!content.dataset.pictureDeletes) return;
 for(const [picture,{hold,seconds}] of Object.entries(JSON.parse(content.dataset.pictureDeletes))){
  if(pendingPictureDeletes.has(picture)) continue;
  void finishPictureDelete(null,picture,async onUndo=>{
   if(seconds>0){
    const toast=heldFetch.showSaved({hold,seconds,onUndo,reason:'Picture deleted.'});
    if(await toast.done.catch(error=>{
     if(error.undone) return true;
     setPictureRows(picture,true,error.message);
     return false;
    })) throw new SendUndone();
   }
   if(saveOutbox.handlesRefusal(hold) ||
      !document.querySelector('[data-list-picture="'+CSS.escape(picture)+'"]')) throw new SendUndone();
   return heldFetch.resume(hold,{requestTimeoutSeconds:listRequestSeconds()});
  });
 }
}
async function finishPictureDelete(key,picture,send,button){
 const pending={restoring:false,reason:''};
 pendingPictureDeletes.set(picture,pending);
 // Start the save first, so the item stays open while its row is out.
 startListSave();
 const answer=key && readEditedAnswer(key);
 setPictureRows(picture,true);
 let saved=false,result;
 const failure='The picture could not be deleted. Try again.';
 const onUndo=()=>{
  pending.restoring=true;
  answer?.undo();
  setPictureRows(picture,false);
  return message=>{
   answer?.repeat();
   pending.restoring=false;
   pending.reason=message;
   setPictureRows(picture,true,message);
  };
 };
 try{
  const response=await send(onUndo);
  result=await response.json().catch(()=>null);
  if(!response.ok){
   setPictureRows(picture,false,result?.reason || failure);
   return;
  }
  for(const line of setPictureRows(picture,true,pending.reason)) line.remove();
  saved=true;
 }catch(error){
  const undone=error instanceof SendUndone;
  setPictureRows(picture,false,undone ? '' : failure);
  if(undone) button?.focus({preventScroll:true});
 }finally{
  pendingPictureDeletes.delete(picture);
  answer?.end(saved,result);
  saving--;
  refreshAfterListSave(saved);
 }
}
document.addEventListener('click',event=>{
 if(!(event.target instanceof Element) || !hiddenListControl(event.target)) return;
 event.preventDefault();
 event.stopPropagation();
},true);
// A tag link filters the List as the Tag menu does: an open row that has the tag stays open.
let pressedTagLink='';
document.addEventListener('click',event=>{
 const titleButton=event.target instanceof Element && event.target.closest('[data-edit-title]');
 if(titleButton && !event.defaultPrevented && event.button===0){showTitleEditor(titleButton);return;}
 const picture=event.target instanceof Element && event.target.closest('[data-delete-picture]');
 if(picture && !event.defaultPrevented && event.button===0){deleteListPicture(picture);return;}
 if(logFolds.handleClick(event)) return;
 const link=event.target instanceof Element && event.target.closest('a[href]');
 if(!link || event.defaultPrevented || event.button!==0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
 // A tag link filters the List behind the card. The browser follows a pressed link only after the Back step of the
 // closed dialog, and that step ends the filter. So go to the tag here, in the history entry of the dialog.
 if(link.hasAttribute('data-list-tag-link')){
  // A page that shows only the item has no List behind it. So the console opens the filtered List.
  if(document.documentElement.hasAttribute('data-list-card-only')){
   if(link.hash) link.href='/console/?'+new URLSearchParams({page:'studio','at.studio':location.pathname+link.hash});
   link.target='_top';
   window.parent.frameElement?.consoleLinkHandler?.(event);
   return;
  }
  event.preventDefault();
  const fromDialog=Boolean(overlayURL);
  closeActiveDialogCard({resume:false});
  if(link.href===location.href) return;
  pressedTagLink=link.href;
  if(fromDialog) location.replace(link.href);
  else location.assign(link.href);
  return;
 }
 const row=recordFromDetail(link);
 if(!row) return;
 if(link.hasAttribute('data-list-linked-card')){
  const key=new URLSearchParams(link.hash.slice(1)).get('item');
  if(key){
   event.preventDefault();
   void showListCard(key,link.textContent,reviewLinkFocus(link),
    {ask:link.hasAttribute('data-list-ask') ? {link,question:''} : undefined});
  }
  return;
 }
 const href=studioReviewCard(link,row);
 if(!href) return;
 event.preventDefault();
 if(activeReview() || [...reviewDialog.querySelectorAll('iframe[data-saving]')].some(frame=>frame.src===href)) return;
 const listCard=activeListCard();
 const returnFocus=listCard?.returnFocus ?? reviewLinkFocus(link);
 const returnEditor=dialogEditorToRestore(listCard);
 if(listCard) clearListOverlay();
 const title='Item '+row.dataset.number+' · '+row.querySelector('[data-label="Item"] strong').textContent;
 if(!listCard && !recordIsOpen(row)){
  const top=row.getBoundingClientRect().top;
  tableView.openCard(row.dataset.key);tableView.apply();
  scrollBy({top:row.getBoundingClientRect().top-top,behavior:'instant'});
 }
 openReviewFrame(href,title,returnFocus,{returnEditor,listCard,sourceKey:row.dataset.key});
});
function openReviewFrame(href,title,returnFocus,{returnEditor,listCard,sourceKey=returnFocus.key}={}){
 const frame=document.createElement('iframe');
 frame.title='Review card';
 frame.consoleLinkHandler=window.frameElement?.consoleLinkHandler;
 frame.style.visibility='hidden';
 frame.studioItemKey=sourceKey;
 // The window shows the answers of the time when it opened. A later answer stays unread.
 const shownReplies=answerRequest(sourceKey);
 frame.startAnswerRead=data=>startAnswerRead(data,sourceKey,shownReplies);
 frame.linkedReviewDrafts=linkedReviewDrafts;
 frame.linkedReviewSaveReports=linkedReviewSaveReports;
 frame.src=href;
 const card={kind:'review',frame,returnFocus,returnEditor,title};
 let parsed;
 const showParsedCard=()=>{
  if(!frame.isConnected) return;
  const doc=frame.contentDocument;
  if(doc===parsed || doc?.URL==='about:blank') return;
  parsed=doc;
  if(!hasDetailEnd(doc?.body?.lastElementChild?.outerHTML ?? '')){
   // The answer is not complete. The hidden frame reads the card again until it is.
   setTimeout(()=>{
    if(!frame.isConnected) return;
    parsed=undefined;
    frame.contentWindow.location.replace(href);
   },detailRetryMs);
   return;
  }
  frame.style.removeProperty('visibility');
  doc.addEventListener('keydown',event=>{
   if(event.key==='Escape' && !event.defaultPrevented && activeDialogCard===card){
    event.preventDefault();closeActiveDialogCard();
   }
  });
 };
 frame.addEventListener('review-card-parsed',showParsedCard);
 frame.addEventListener('load',showParsedCard);
 frame.addEventListener('review-card-sending',()=>{
  removeReviewOffer(card);
  hideReviewCard(card);
  reopenReturnedReview();
 });
 frame.addEventListener('review-card-undo',()=>{
  offerReturnedReview(card);
 });
 frame.addEventListener('review-card-busy',()=>{
  const busy=frame.hasAttribute('data-saving');
  if(activeDialogCard===card) reviewClose.disabled=busy;
  else if(!busy && !returnedReviews.includes(card)){
   returnedReviews.push(card);
   reopenReturnedReview();
  }
 });
 frame.addEventListener('review-card-saved',event=>{
  if(activeDialogCard===card) reviewClose.disabled=false;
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
 if(listCard){
  placeListNotices();
  reviewClose.focus({preventScroll:true});
 }
}
function openStoredQuestion(key){
 const query=new URLSearchParams({'stored-question':key});
 openReviewFrame(studioCardPath+'?'+query,'Question',{key,restore:()=>content.querySelector('#list-search')?.focus({preventScroll:true})});
}
// The Go entry of an old console tab opens this place (List 5904).
const goPlace=/#go-requests$/,needsMePlace='#show=needs-me';
function expandStudioNumber(){
 if(goPlace.test(location.hash)) history.replaceState(null,'',needsMePlace);
 const number=/^#L([1-9][0-9]*)$/.exec(location.hash)?.[1];
 if(!number) return;
 const keys=new Set([...pendingStudioRows.keys(),...closedKeys,
  ...Array.from(content.querySelectorAll('[data-list-item]'),row=>row.dataset.key)]);
 const matches=[...keys].filter(key=>key.endsWith('/L'+number));
 if(matches.length===1) history.replaceState(null,'','#'+new URLSearchParams({item:matches[0]}));
}
expandStudioNumber();
const storedQuestion=recordPlaceParams().get('stored-question');
const savedStudioTop=tableView.place({revealOnLoad:true});
tableView.bind();bindListControls();tableView.apply(true);
restoreStudioDrafts();
markSavedAnswers();
if(pendingStudioRows.size){
 void loadStudioRows(savedStudioTop).catch(()=>{
  if(!pendingStudioRows.size) return;
  refreshAfterListSave(true);
 });
}
if(storedQuestion) openStoredQuestion(storedQuestion);
content.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || event.defaultPrevented || event.isComposing || event.target.closest('[data-title-editor],[data-description-editor]') ||
    document.querySelector('dialog[open]') ||
    window.frameElement?.closest('dialog[open]')) return;
 const item=tableView.openItem;
 if(!item || item.hidden || recordFromDetail(event.target)!==item ||
    event.target.closest('[role="menu"],[role="listbox"],[popover]')) return;
 event.preventDefault();
 discardShownEdits(item);
 tableView.closeCard(item.dataset.key);
 tableView.apply();
});
addEventListener('popstate',event=>{
 if(returningFromOverlay){
  returningFromOverlay=false;
  if(reviewDialog.open) pushOverlay();
  else restoreScrollMode();
  return;
 }
 if(overlayURL){
  overlayURL='';
  dismissItemWindow();
  if(reviewDialog.open) pushOverlay();
  else restoreScrollMode();
  return;
 }
 tableView.restorePlace(event);
});
addEventListener('hashchange',event=>{
 const keepOpen=event.newURL===pressedTagLink;
 pressedTagLink='';
 expandStudioNumber();
 tableView.restorePlace(event,{keepOpen});
});
window.consoleNavigate=place=>{
 const target=new URL(place.replace(goPlace,needsMePlace),location.href);
 const params=recordPlaceParams({},target);
 const question=params.get('stored-question');
 if(question){
  closeActiveDialogCard({resume:false});
  openStoredQuestion(question);
  return;
 }
 const key=params.get('item');
 const review=activeReview();
 const dialogEditor=descriptionEditor(activeListCard()?.item) ?? activeDialogCard?.returnEditor?.editor;
 const editor=dialogEditor ?? descriptionEditor(tableView.openItem);
 if(key && (editor || review)){
  const returnFocus=editor ? descriptionFocus(editor) : review.returnFocus;
  if(editor && !dialogEditor && returnFocus.key===resolveListKey(content,key)){
   closeActiveDialogCard({resume:false});
   return;
  }
  const label='Item #'+key.split('/').at(-1).replace(/^L/,'');
  void showListCard(key,label,returnFocus,{readMissing:true});
  return;
 }
 closeActiveDialogCard({resume:false});
 const address=target.pathname+'#'+params;
 if(address!==location.pathname+location.search+location.hash){
  tableView.saveDeparturePlace();
  history.pushState(null,'',address);
 }
 if(!key || !tableView.followItemLink({inheritFilters:true,revealInView:true})) tableView.restorePlace();
};
const pageRefresh=createPageRefresh(refresh,()=>content.dataset.refreshSeconds,undefined,
 studioStatus.dataset.studioEtag ? {...pageRefreshFacts(),answeredAt:Date.now()/1000} : undefined);
// The server sent a kept page that is out of date. This read waits for the new version.
if(studioStatus.dataset.studioOld!==undefined)
 void pageRefresh.refresh(true);
if(!studioCardHost) restorePictureDeletes();
function refreshAfterNewItem(){
 listSaveVersion++;
 refreshAfterListSave(true);
}
document.addEventListener('review-item-saved',refreshAfterNewItem);
document.addEventListener('review-item-created',refreshAfterNewItem);
scheduleParkExpiry(pageRefreshFacts(),performance.getEntriesByType('navigation')[0]?.requestStart ?? 0);
// In a page_frame Studio card host, the Studio shows only its item overlay (List 2626).
if(studioCardHost){
 document.documentElement.toggleAttribute('data-list-card-only',true);
 const host=window.frameElement;
 window.studioCardOnly={open(key){
  const label='Item #'+key.split('/').at(-1).replace(/^L/,'');
  void showListCard(key,label,{key,restore:()=>host.dispatchEvent(new Event('studio-card-closed'))},{readMissing:true});
 }};
 host.dispatchEvent(new Event('studio-card-ready'));
}
void loadListCounts();
// A new batch can move the end marker before the browser reports its position.
if(!pendingStudioRows.size) watchClosedRowsEnd();
loadClosedRowsWhenShown();
for(const row of content.querySelectorAll('[data-list-item]')) void followRunningSend(row);
''' + studio_page.org_script(pill_text("state")) + '''})();''')


def list_script(definition: workflow.Definition, *, work: bool) -> str:
    return "".join(part for part in list_script_parts(definition) if work or not isinstance(part, WorkPreview))


def list_script_version(script: str, *, work: bool) -> str:
    return page_version.script_version(*VERSION_PARTS[:-1], *((MOCKUP_STYLE, plan_panel.STYLE) if work else ()), script)


SCRIPT = list_script(workflow.FIXED, work=False)
WORK_SCRIPT = list_script(workflow.FIXED, work=True)
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, STYLE, studio_page.STYLE, DIALOGS, SCHEDULE_TEMPLATES, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)
WORK_VERSION = list_script_version(WORK_SCRIPT, work=True)
