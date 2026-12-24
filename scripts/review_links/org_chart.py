"""Show the org chart view of the Studio and one queue for each person (List 1103).

Each producer has a column. Its showrunners are under it, and their units are under them.
A showrunner with units of two producers shows under each one, with only the units of that producer.
Each person shows the count of their own queue. A click opens the queue under the chart.
"""
from __future__ import annotations

import html
import json
import re
import secrets
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.lib.user_zone import user_zone
from scripts.production import (
    list_records, list_settings, owner_work, pause_tree, producer_map, queue_move, staff, the_list, workflow,
)
from scripts.production.work_read import WorkRow
from scripts.review_links import change_page, list_page, page_frame, review_actions, setting_controls, staff_names, studio_page

QUEUE_ACTIONS = frozenset(("queue-bottom", "queue-top", "queue-move", "queue-start"))
_ITEM_ID = re.compile(r"L[1-9]\d*")
_PARTS = (
    list_records.ItemState.WORKING,
    list_records.ItemState.QUEUED,
    list_records.ItemState.SCHEDULED,
    list_records.ItemState.NEW,
)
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
    """The List producer, Dec 1: a member with no producer shows in one last column, so that it is not hidden."""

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

    A unit shows when it owns an open item (the List producer, Dec 1). The columns go in the order of the producer tabs.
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
    # The List producer, Dec 1 17:45: the columns use the order of the producer tabs of the List view.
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
    covered = pause_tree.paused_descendants(names.members, producer_map.read_rows())
    has_switches = False

    def member(person: Person, body: str) -> str:
        nonlocal has_switches
        has_switches = True
        row = person.row
        running = pause_tree.can_run(row)
        checked = setting_controls.switch(f"Run {row.name}", on=running, disabled=row.id in covered,
            binding=setting_controls.SwitchData(setting_controls.SwitchHook.PAUSE_MEMBER, row.id))
        return (f'<div class="org-pause-person" data-staff-id="{html.escape(row.id)}"'
                + ('' if running else ' data-paused') + f'>{body}{checked}</div>')

    def branch(nodes: str) -> str:
        return f'<ul class="org-tree">{nodes}</ul>' if nodes else ''

    def column_html(column: Column) -> str:
        head = _head_html(column, names, open_id, pictures)
        if isinstance(column.head, Person):
            head = member(column.head, head)
        shown = {team.lead.row.id for team in column.teams}
        children: dict[str, list[Team]] = {}
        for team in column.teams:
            parent = team.lead.row.parent
            owner = parent.id if isinstance(parent, staff.ReportsTo) and parent.id in shown else ""
            children.setdefault(owner, []).append(team)

        def team_html(team: Team, parents: frozenset[str]) -> str:
            identity = team.lead.row.id
            nodes = ''.join(f'<li>{member(unit, _node_html(unit, names, open_id))}</li>' for unit in team.units)
            nodes += ''.join(team_html(child, parents | {identity}) for child in children.get(identity, ())
                             if child.lead.row.id not in parents | {identity})
            return f'<li>{member(team.lead, _node_html(team.lead, names, open_id))}{branch(nodes)}</li>'

        tree = branch(''.join(team_html(team, frozenset()) for team in children.get("", ())))
        return ('<div class="org-col">' + head + '<div class="org-pause-progress" data-pause-progress hidden>'
                + '<progress aria-label="Sessions processed"></progress><span role="status"></span></div>' + tree + '</div>')

    body = ''.join(column_html(column) for column in columns)
    style = f'<style>{setting_controls.SWITCH_STYLE}</style>' if has_switches else ''
    return style + f'<p class="org-failure" data-org-pause-error role="alert" hidden></p><div class="org-chart">{body}</div>'


@dataclass(frozen=True)
class QueueContext:
    """What one queue render reads besides the rows."""

    records: Mapping[str, list_records.ListSummary]
    names: staff_names.StaffNames
    members: staff.StaffSnapshot
    secret: str
    today: datetime
    definition: workflow.Definition


def _pills(word: str | None, item: list_records.ListSummary, context: QueueContext) -> str:
    pills: list[str] = []
    if word is not None and word in list_records.ItemMark:
        mark = list_records.ItemMark(word)
        label = html.escape(context.definition.word(mark))
        pills.append(f'<span class="list-state {list_page.MARK_TONES[mark]}">{label}</span>')
    if item.has_unread_reply:
        label = html.escape(context.definition.word(list_records.ItemMark.NEW_ANSWER))
        pills.append(f'<span class="list-state state-working">{label}</span>')
    if the_list.parking_active(item.parked_until, context.today):
        pills.append('<span class="list-state muted">Parked</span>')
    return ''.join(pills)


def _row_html(row: QueueItem | WorkRow[list_records.ListSummary], context: QueueContext) -> str:
    if isinstance(row, WorkRow):
        item = row.item
        state, place = row.state, row.place
        mark = next((word for word in list_records.ItemMark if word in item.marks), None)
        producer_row = context.members.by_id(item.producer)
        top = (producer_row is not None and isinstance(producer_row.top_item, staff.TopItem)
               and producer_row.top_item.number == item.number)
    else:
        item = context.records[row["id"]]
        state, place, mark, top = row["state"], row["place"], row["mark"], row["top"]
    number = item.number
    parked = the_list.parking_active(item.parked_until, context.today)
    lead = ''
    if isinstance(place, int):
        lead = (f'<button type="button" class="org-grip" data-org-grip aria-label="Move item {number}">{_GRIP}</button>'
                + f'<span class="org-place">{place}</span>')
    number_html = f'<a class="org-num" href="{list_page.item_link(item.keeper, item.number)}">#{number}</a>'
    producer = (f'<span class="org-by"{context.names.style(item.producer)}>'
                + html.escape(context.members.page_name(item.producer)) + '</span>')
    kind = list_page.type_icon(item.kind, draw_icon=page_frame.icon_svg, definition=context.definition)
    end = ''
    if state == "Working":
        eta = list_page.item_eta_text(item, context.today)
        end = f'<span class="org-eta">{html.escape(eta)}</span>'
    elif state == "Scheduled":
        schedule = list_page.schedule_display(list_records.load(item.keeper, item.id))
        if label := list_page.schedule_label(schedule, context.today):
            end = f'<span class="org-eta org-when">{html.escape(label)}</span>'
    elif state == "New":
        end = ''.join(f'<button type="button" data-org-action="{action}">{label}</button>' for action, label in (
            ("queue-bottom", "Bottom of queue"), ("queue-top", "Top of queue"), ("queue-start", "Start now")))
    request = secrets.token_hex(16)
    token = list_page.signed_token(context.secret, item.keeper, item.id, request)
    signed = f' data-key="{html.escape(item.key, quote=True)}" data-request="{request}" data-token="{token}"'
    flag = list_page.TOP_ITEM_MARK if top else ''
    return (f'<li class="org-row{" org-parked" if parked else ""}" data-org-row="{item.id}"{signed}>'
            + f'<span class="org-lead">{lead}</span>{number_html}{producer}'
            + f'<span class="org-item">{flag}{kind}<span class="org-title">{html.escape(item.title)}</span>'
            + _pills(mark, item, context) + f'</span><span class="org-end">{end}</span></li>')


def queue_html(person: staff.StaffRow, queue: OwnerQueue | tuple[WorkRow[list_records.ListSummary], ...],
               context: QueueContext, pictures: Path) -> str:
    """Keep the order of the read within each part of the queue."""
    items = queue if isinstance(queue, tuple) else queue["items"]
    picture = (studio_page.picture_html(pictures, person.id, f"org-queue:{person.id}", 26) if person.kind == "producer" else ""
               ) or _initial(person.name)
    head = ('<div class="org-queue-head"><button type="button" class="org-fold" data-org-fold'
            + f' aria-label="Fold the queue of {html.escape(person.name, quote=True)}">{_CHEVRON}</button>{picture}'
            + f'<b{context.names.style(person.id)}>{html.escape(person.name)}</b>'
            + f'<small>{_items_text(len(items))}</small>'
            + '<p class="org-queue-error" data-org-error role="alert" hidden></p></div>')
    parts = ''
    for part in _PARTS:
        state = part.value
        rows = [row for row in items if (row.state if isinstance(row, WorkRow) else row["state"]) == state]
        if not rows:
            continue
        label = html.escape(context.definition.word(part))
        eta = '<span class="org-eta-head">ETA</span>' if state == "Working" else ''
        parts += (f'<section class="org-part" data-org-part="{state}"><header><h3>{label}</h3>'
                  + f'<span class="org-n">{len(rows)}</span>{eta}</header>'
                  + '<ol>' + ''.join(_row_html(row, context) for row in rows) + '</ol></section>')
    if not parts:
        parts = '<p class="org-empty">The queue is empty.</p>'
    return (f'<div class="org-queue" data-org-owner="{html.escape(person.id, quote=True)}">{head}{parts}</div>')


def _old_counts(open_id: str) -> tuple[set[str], dict[str, int], dict[str, list_records.ListSummary]]:
    summaries = sorted((row.summary for row in the_list.list_projections().rows), key=the_list.order)
    owners = {str(row.owner) for row in summaries if row.state is not list_records.ItemState.CLOSED}
    open_rows = {(str(row.owner), row.id): row for row in summaries if row.state is not list_records.ItemState.CLOSED
                 and row.kind is not list_records.ItemType.QUESTION}
    counts: dict[str, int] = {}
    selected: dict[str, list_records.ListSummary] = {}
    for (owner, identity), row in open_rows.items():
        if row.state not in (list_records.ItemState.WORKING, list_records.ItemState.QUEUED, list_records.ItemState.NEW):
            continue
        counts[owner] = counts.get(owner, 0) + 1
        if owner == open_id:
            selected[identity] = row
    return owners, counts, selected


def fragment(root: Path, open_id: str) -> str:
    """Read the chart counts and the selected owner's queue."""
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    model = list_page.studio_model(members)
    selected: dict[str, list_records.ListSummary] = {}
    work: tuple[WorkRow[list_records.ListSummary], ...] | owner_work.UnreadableOrder = ()
    if model is list_settings.Model.NEW:
        counts: dict[str, int] = {}
        identities = {row.id for kind in ("producer", "showrunner", "unit") for row in staff.active(members, kind)}
        read = owner_work.read_many(identities)
        owners = read.open_owners
        for owner, result in read.by_owner.items():
            rows = result.rows if isinstance(result, owner_work.UnreadableOrder) else result
            shown = tuple(row for row in rows if row.state in _PARTS)
            counts[owner] = len(shown)
            if owner == open_id:
                work = result if isinstance(result, owner_work.UnreadableOrder) else shown
    else:
        owners, counts, selected = _old_counts(open_id)
    columns = chart(members, counts, owners)
    pictures = studio_page.avatar_root()
    body = chart_html(columns, names, open_id, pictures)
    if (person := people(columns).get(open_id)) is not None:
        if model is list_settings.Model.NEW:
            if isinstance(work, owner_work.UnreadableOrder):
                raise work.error
            queue = work
        else:
            rows = the_list.owner_queue(person.id, selected.values(), members)
            queue = cast(OwnerQueue, json.loads(the_list.queue_json(person.id, rows)))
        context = QueueContext(selected, names, members, list_page.form_secret(root),
                               the_list.now().astimezone(user_zone()), workflow.read())
        body += queue_html(person, queue, context, pictures)
    return body


def save(root: Path, body: str, *, token_checked: bool = False) -> review_actions.ListFeedbackDelivery | change_page.NoMessageDelivery:
    """Save one queue action of the view. Start now sends the owner a start message."""
    fields = list_page.list_action_fields(body)
    address = list_page.ListActionRequest.read(root, fields, token_checked=token_checked)
    keeper, identity, action, words = address.keeper, address.identity, fields["action"][0], fields["words"][0]
    if action in ("queue-move", "queue-bottom", "queue-top"):
        request = list_records.PageRequest(address.request, action, words)
        target = words if action == "queue-move" else ""
        if target and not _ITEM_ID.fullmatch(target):
            raise list_records.ListError("Move the item onto a row of this queue.")
        keepers: dict[str, staff.StaffId] = {}
        if action in ("queue-move", "queue-bottom") and list_page.new_model(keeper):
            keepers = queue_move.complete_order(keeper, identity, request)
        if target:
            the_list.move_before(keeper, identity, target, target_keeper=keepers.get(target, keeper), request=request)
        else:
            _ = the_list.queue_item(keeper, identity, top=action == "queue-top", source=list_records.PAGE_SOURCE,
                                    page=request)
        return change_page.NoMessageDelivery()
    if action != "queue-start":
        raise list_records.ListError("Use a button of the queue view.")
    return list_page.start(address, work_on_now=False)
