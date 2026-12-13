"""Show the org chart view of the Studio and one queue for each person (List 1103).

Each producer has a column. Its showrunners are under it, and their units are under them.
A showrunner with units of two producers shows under each one, with only the units of that producer.
The count of a person is its own queue: Working, Queued and New. A click opens the queue under the chart.
"""
from __future__ import annotations

import html
import json
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.lib.user_zone import user_zone
from scripts.production import producer_map, staff, the_list
from scripts.review_links import change_page, list_page, page_frame, review_actions, staff_names, studio_page

QUEUE_ACTIONS = frozenset(("queue-bottom", "queue-top", "queue-move", "queue-start"))
_ITEM_ID = re.compile(r"L[1-9]\d*")
_PARTS: tuple[tuple[Literal["Working", "Queued", "New"], str], ...] = (
    ("Working", "Working"), ("Queued", "Queued"), ("New", "New"))
_CHEVRON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6" fill="none" stroke="currentColor"'
            ' stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>')
_GRIP = ('<svg viewBox="0 0 10 16" aria-hidden="true">' + ''.join(
    f'<circle cx="{x}" cy="{y}" r="1.5"/>' for y in (3, 8, 13) for x in (2, 8)) + '</svg>')


class QueueItem(TypedDict):
    """One row of the queue read format of Phase 1 (`the_list.py queue --owner <id> --json`)."""

    id: str
    title: str
    state: Literal["Working", "Queued", "New"]
    place: int | None
    work_group: str | None
    mark: str | None
    top: bool


class OwnerQueue(TypedDict):
    owner: str
    items: list[QueueItem]


@dataclass(frozen=True)
class Person:
    row: staff.StaffRow
    count: int


@dataclass(frozen=True)
class Team:
    """A showrunner under one producer, with only the units that report to that producer."""

    lead: Person
    units: tuple[Person, ...]


class NoProducer(Enum):
    """morty, Dec 1: a member with no producer shows in one last column, so that it is not hidden."""

    COLUMN = "No producer"


@dataclass(frozen=True)
class Column:
    head: Person | NoProducer
    teams: tuple[Team, ...]


def _rank(person: Person) -> tuple[int, str]:
    return -person.count, person.row.name


def _team_rank(team: Team) -> tuple[int, str]:
    return _rank(team.lead)


def chart(members: staff.StaffSnapshot, counts: Mapping[str, int], owners: Collection[str]) -> tuple[Column, ...]:
    """Place each showrunner under the producer of its own row and under the producer of each shown unit.

    A unit shows when it owns an open item (morty, Dec 1). The columns go in the order of the producer tabs.
    """
    producers = {row.id: row for row in staff.active(members, "producer")
                 if not isinstance(row.retirement, staff.RetiredProducer)}

    def person(row: staff.StaffRow) -> Person:
        current = page_frame.owner_row(members, row.id) or row
        return Person(current, counts.get(current.id, 0))

    def producer_of(identity: staff.StaffId) -> staff.StaffId | NoProducer:
        found = producer_map.producer_for(identity, members)
        if isinstance(found, producer_map.MappedProducer) and found.producer.id in producers:
            return found.producer.id
        return NoProducer.COLUMN

    leads = list(staff.active(members, "showrunner"))
    shown_leads = {row.id for row in leads}
    units: dict[staff.StaffId, dict[staff.StaffId | NoProducer, list[Person]]] = {}
    for unit in staff.active(members, "unit"):
        if unit.id not in owners:
            continue
        lead = producer_map.showrunner_of(unit, members)
        if lead.id not in shown_leads:
            leads.append(unit)  # A unit with no active showrunner stands at the showrunner level.
        else:
            units.setdefault(lead.id, {}).setdefault(producer_of(unit.id), []).append(person(unit))
    teams: dict[staff.StaffId | NoProducer, list[Team]] = {}
    for lead in leads:
        groups = units.get(lead.id, {})
        for key in dict.fromkeys((producer_of(lead.id), *groups)):
            teams.setdefault(key, []).append(Team(person(lead), tuple(sorted(groups.get(key, ()), key=_rank))))
    # morty, Dec 1 17:45: the columns use the order of the producer tabs of the List view.
    columns = [Column(person(row), tuple(sorted(teams.get(identity, ()), key=_team_rank)))
               for identity, row in sorted(producers.items(), key=lambda pair: list_page.staff_order(members, pair[0]))]
    if orphans := teams.get(NoProducer.COLUMN):
        columns.append(Column(NoProducer.COLUMN, tuple(sorted(orphans, key=_team_rank))))
    return tuple(columns)


def people(columns: Iterable[Column]) -> dict[str, staff.StaffRow]:
    """Every person in the chart by staff id."""
    found: dict[str, staff.StaffRow] = {}
    for column in columns:
        if isinstance(column.head, Person):
            found[column.head.row.id] = column.head.row
        for team in column.teams:
            found[team.lead.row.id] = team.lead.row
            found.update((unit.row.id, unit.row) for unit in team.units)
    return found


def _initial(name: str, css: str = "org-initial") -> str:
    return f'<span class="{css}" aria-hidden="true">{html.escape(name[:1].upper())}</span>'


def _opens(identity: str, open_id: str) -> str:
    expanded = "true" if identity == open_id else "false"
    return f' data-org-person="{html.escape(identity, quote=True)}" aria-expanded="{expanded}" aria-controls="org-queue"'


def _items_text(count: int) -> str:
    return f"{count} item" if count == 1 else f"{count} items"


def _head_html(column: Column, names: staff_names.StaffNames, open_id: str, pictures: Path) -> str:
    if isinstance(column.head, NoProducer):
        return ('<div class="org-producer org-none"><span class="org-picture" aria-hidden="true"></span>'
                + f'<span><span class="org-name">{column.head.value}</span></span></div>')
    row = column.head.row
    picture = studio_page.picture_html(pictures, row.id, f"org:{row.id}", 56) or _initial(row.name, "org-picture")
    return (f'<button type="button" class="org-producer"{_opens(row.id, open_id)}>{picture}'
            + f'<span><span class="org-name"{names.style(row.id)}>{html.escape(row.name)}</span>'
            + f'<span class="org-count">{_items_text(column.head.count)}</span></span></button>')


def _node_html(person: Person, names: staff_names.StaffNames, open_id: str) -> str:
    row = person.row
    zero = " zero" if person.count == 0 else ""
    return (f'<button type="button" class="org-node org-{row.kind}"{_opens(row.id, open_id)}>' + _initial(row.name)
            + f'<span class="org-name"{names.style(row.id)}>{html.escape(row.name)}</span>'
            + f'<span class="org-count{zero}">{person.count}</span></button>')


def chart_html(columns: Iterable[Column], names: staff_names.StaffNames, open_id: str, pictures: Path) -> str:
    """Render one card with one column for each producer and its tree of people."""
    body = ''.join(
        '<div class="org-col">' + _head_html(column, names, open_id, pictures)
        + ('<ul class="org-tree">' + ''.join(
            '<li>' + _node_html(team.lead, names, open_id)
            + ('<ul class="org-tree">' + ''.join(f'<li>{_node_html(unit, names, open_id)}</li>' for unit in team.units)
               + '</ul>' if team.units else '') + '</li>' for team in column.teams) + '</ul>' if column.teams else '')
        + '</div>' for column in columns)
    return f'<div class="org-chart">{body}</div>'


@dataclass(frozen=True)
class QueueContext:
    """What one queue render reads besides the rows."""

    records: Mapping[str, list_page.ListRecord]
    names: staff_names.StaffNames
    members: staff.StaffSnapshot
    secret: str
    today: datetime


def _pills(row: QueueItem, item: the_list.ListItem | None, today: datetime) -> str:
    pills: list[str] = []
    if (word := row["mark"]) is not None and word in the_list.ItemMark:
        mark = the_list.ItemMark(word)
        pills.append(f'<span class="list-state {list_page.MARK_TONES[mark]}">{mark.value}</span>')
    if item is not None and the_list.unread_answer_ids(item):
        pills.append('<span class="list-state state-working">New answer</span>')
    if item is not None and the_list.parking_active(item.parked_until, today):
        pills.append('<span class="list-state muted">Parked</span>')
    return ''.join(pills)


def _row_html(row: QueueItem, context: QueueContext) -> str:
    entry = context.records.get(row["id"])
    item = entry.item if entry is not None else None
    number = row["id"].removeprefix("L")
    parked = item is not None and the_list.parking_active(item.parked_until, context.today)
    lead = ''
    if row["state"] == "Queued":
        lead = (f'<button type="button" class="org-grip" data-org-grip aria-label="Move item {number}">{_GRIP}</button>'
                + f'<span class="org-place">{row["place"]}</span>')
    if entry is not None:
        number_html = f'<a class="org-num" href="{list_page.item_link(entry.keeper, entry.item.number)}">#{number}</a>'
        producer = (f'<span class="org-by"{context.names.style(entry.item.producer)}>'
                    + html.escape(context.members.page_name(entry.item.producer)) + '</span>')
        kind = list_page.type_icon(the_list.item_type(entry.item), draw_icon=page_frame.icon_svg)
    else:
        number_html, producer, kind = f'<span class="org-num">#{number}</span>', '<span class="org-by"></span>', ''
    end = ''
    if row["state"] == "Working" and item is not None:
        eta = list_page.item_eta_text(item, context.today)
        end = f'<span class="org-eta">{html.escape(eta)}</span>'
    elif row["state"] == "New" and entry is not None:
        end = ''.join(f'<button type="button" data-org-action="{action}">{label}</button>' for action, label in (
            ("queue-bottom", "Bottom of queue"), ("queue-top", "Top of queue"), ("queue-start", "Start now")))
    signed = ''
    if entry is not None:
        request, token = list_page.signed_item_request(entry, context.secret)
        signed = (f' data-key="{html.escape(entry.key, quote=True)}" data-request="{html.escape(request, quote=True)}"'
                  + f' data-token="{token}"')
    flag = list_page.TOP_ITEM_MARK if row["top"] else ''
    return (f'<li class="org-row{" org-parked" if parked else ""}" data-org-row="{html.escape(row["id"], quote=True)}"{signed}>'
            + f'<span class="org-lead">{lead}</span>{number_html}{producer}'
            + f'<span class="org-item">{flag}{kind}<span class="org-title">{html.escape(row["title"])}</span>'
            + _pills(row, item, context.today) + f'</span><span class="org-end">{end}</span></li>')


def queue_html(person: staff.StaffRow, queue: OwnerQueue, context: QueueContext, pictures: Path) -> str:
    """Render the open queue: Working, then Queued in its order, then New."""
    picture = (studio_page.picture_html(pictures, person.id, f"org-queue:{person.id}", 26) if person.kind == "producer" else ""
               ) or _initial(person.name)
    head = ('<div class="org-queue-head"><button type="button" class="org-fold" data-org-fold'
            + f' aria-label="Fold the queue of {html.escape(person.name, quote=True)}">{_CHEVRON}</button>{picture}'
            + f'<b{context.names.style(person.id)}>{html.escape(person.name)}</b>'
            + f'<small>{_items_text(len(queue["items"]))}</small>'
            + '<p class="org-queue-error" data-org-error role="alert" hidden></p></div>')
    parts = ''
    for state, label in _PARTS:
        rows = [row for row in queue["items"] if row["state"] == state]
        if not rows:
            continue
        eta = '<span class="org-eta-head">ETA</span>' if state == "Working" else ''
        parts += (f'<section class="org-part" data-org-part="{state}"><header><h3>{label}</h3>'
                  + f'<span class="org-n">{len(rows)}</span>{eta}</header>'
                  + '<ol>' + ''.join(_row_html(row, context) for row in rows) + '</ol></section>')
    if not parts:
        parts = '<p class="org-empty">The queue is empty.</p>'
    return (f'<div class="org-queue" data-org-owner="{html.escape(person.id, quote=True)}">{head}{parts}</div>')


def queues(items: Iterable[the_list.ListItem], owners: Iterable[str],
           members: staff.StaffSnapshot) -> dict[str, OwnerQueue]:
    """Read each owner's queue in the Phase 1 read format."""
    mine: dict[str, list[the_list.ListItem]] = {}
    for item in items:
        mine.setdefault(str(item.owner), []).append(item)
    found: dict[str, OwnerQueue] = {}
    for owner in owners:
        identity = staff.StaffId(owner)
        rows = the_list.owner_queue(identity, mine.get(owner, ()), members)
        found[owner] = cast(OwnerQueue, json.loads(the_list.queue_json(identity, rows)))
    return found


def fragment(root: Path, open_id: str) -> str:
    """Read queue counts from the headers and load items for the open queue."""
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    summaries = sorted(the_list.list_summaries(), key=the_list.order)
    owners = {str(row.owner) for row in summaries if row.state is not the_list.ItemState.CLOSED}
    open_rows = {(str(row.owner), row.id): row for row in summaries if row.state is not the_list.ItemState.CLOSED
                 and row.kind is not the_list.ItemType.QUESTION}
    counts: dict[str, int] = {}
    queue_ids: set[str] = set()
    for (owner, identity), row in open_rows.items():
        if row.state not in (the_list.ItemState.WORKING, the_list.ItemState.QUEUED, the_list.ItemState.NEW):
            continue
        counts[owner] = counts.get(owner, 0) + 1
        if owner == open_id:
            queue_ids.add(identity)
    columns = chart(members, counts, owners)
    pictures = studio_page.avatar_root()
    body = chart_html(columns, names, open_id, pictures)
    if (person := people(columns).get(open_id)) is not None:
        entries = [list_page.ListRecord(row.keeper, item) for row in summaries if row.id in queue_ids
                   and row.state is not the_list.ItemState.CLOSED
                   and (item := the_list.load_summary_item(row)) is not None
                   and item.state is not the_list.ItemState.CLOSED]
        queue = queues((entry.item for entry in entries), [open_id], members)[open_id]
        context = QueueContext({entry.item.id: entry for entry in entries}, names, members, list_page.form_secret(root),
                               the_list.now().astimezone(user_zone()))
        body += queue_html(person, queue, context, pictures)
    return body


def _start_words(keeper: staff.StaffId, item: the_list.ListItem, dated: bool) -> str:
    if dated:
        return f"Studio: nate started item {item.number} from your queue."
    return (f"Studio: nate started item {item.number} from your queue. No ETA yet."
            + f" Give it an ETA: `{the_list.start_eta_command(keeper, item.id)}`.")


def save(root: Path, body: str) -> review_actions.ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Save one queue action of the view. Start now sends the owner a start message."""
    fields = list_page.list_action_fields(body)
    address = list_page.ListActionRequest.read(root, fields)
    keeper, identity, action, words = address.keeper, address.identity, fields["action"][0], fields["words"][0]
    if action == "queue-move":
        if words and not _ITEM_ID.fullmatch(words):
            raise the_list.ListError("Move the item onto a row of this queue.")
        if words:
            the_list.move_before(keeper, identity, words)
        else:
            _ = the_list.queue_item(keeper, identity, top=False, source=the_list.PAGE_SOURCE)
        return change_page.NoMessageDelivery()
    if action in ("queue-bottom", "queue-top"):
        _ = the_list.queue_item(keeper, identity, top=action == "queue-top", source=the_list.PAGE_SOURCE)
        return change_page.NoMessageDelivery()
    if action != "queue-start":
        raise the_list.ListError("Use a button of the queue view.")
    item = the_list.load(keeper, identity)
    undated = item.eta is the_list.EtaStatus.NO_ETA_YET or the_list.working_without_person(item)
    changes: the_list.ItemChanges = {"eta": the_list.EtaStatus.NO_ETA_YET} if undated else {}
    started = the_list.start_item(keeper, identity, changes, source=the_list.PAGE_SOURCE)
    if isinstance(started.owner, the_list.UnassignedOwner):
        return change_page.NoMessageDelivery()
    feedback = the_list.save_feedback(keeper, identity, the_list.PageFeedback(
        address.request, _start_words(keeper, started, not undated), recipient=started.owner,
        origin=the_list.PageNoticeOrigin.STUDIO))
    if feedback.state != "pending":
        return change_page.NoMessageDelivery()
    return review_actions.ListFeedbackDelivery(keeper, identity, address.request)
