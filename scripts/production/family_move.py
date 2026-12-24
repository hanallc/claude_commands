"""Move one record family of the old Review into its List items, and check the result (List 1103 step 14).

Run ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move.py with one of these commands:

plan FAMILY    show the counts and the items that get words; change nothing
map FAMILY --out FILE    write the map for approval
move FAMILY --map FILE   compare the map during the stop, move the family and check the result
release FAMILY   check again, write the route and release the stop
check FAMILY   check the sources, destinations, history, question number links and routes

A move keeps each old file as it is. The saved plan holds the checksum and the destination of each old record,
so each later check compares the live records with the records at the time of the move.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict, cast, final, override
from urllib.parse import quote
from zoneinfo import ZoneInfo

from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.showrunner_state import state_root
from scripts.list_stop import admission, list_stop
from scripts.production import change_move, investigation, issues
from scripts.production import list_exchange, list_records, list_settings, obsolete_records, staff, the_list, update_registration
from scripts.production import efficiency_move, proposal_issue, proposal_move
from scripts.production.list_destination import ListDestination
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_page, new_item_dialog, review_events, review_items

STORED = ""
"""The destination of a closed old record that has no item. It stays stored and read only."""
SHOWN_LINKS = 3


class MoveFault(ValueError):
    """The move cannot start, or its result is wrong."""


class PlannedRecord(TypedDict):
    key: str
    path: str
    digest: str
    item: str
    open: bool
    group: str
    unread: NotRequired[bool]
    item_digest: NotRequired[str]
    report_digest: NotRequired[str]
    state: NotRequired[str]


class LogAddition(TypedDict):
    count: int
    digest: str


@dataclass(frozen=True)
class Plan:
    """The old records of a family at the time of the move."""
    family: Family
    keeper: staff.StaffId
    records: tuple[PlannedRecord, ...]
    writes: tuple[str, ...] = ()
    delivered: tuple[str, ...] = ()
    logs: dict[str, LogAddition] = field(default_factory=dict)
    history: dict[str, str] = field(default_factory=dict)
    slots: dict[str, str] = field(default_factory=dict)
    pictures: dict[str, str] = field(default_factory=dict)
    checksums: dict[str, str] = field(default_factory=dict)

    def moved(self) -> tuple[PlannedRecord, ...]:
        return tuple(record for record in self.records if record["item"] != STORED)


@dataclass(frozen=True, kw_only=True)
class PreparedItems(Plan):
    """Keep the items from the digest read until the move has prepared each write."""
    items: dict[str, list_records.ListItem]


class GroupCounts(TypedDict):
    count: int
    states: dict[str, int]
    keys: NotRequired[list[str]]


def group_counts(plan: Plan) -> dict[str, GroupCounts]:
    result: dict[str, GroupCounts] = {}
    for group in sorted({row["group"] for row in plan.records}):
        rows = [row for row in plan.records if row["group"] == group]
        states = Counter(row.get("state", "stored") for row in rows)
        result[group] = {"count": len(rows), "states": dict(states)}
        if len(rows) < 5:
            result[group]["keys"] = [row["key"] for row in rows]
    return result


class _PlanFile(TypedDict):
    checksums: NotRequired[dict[str, str]]
    groups: NotRequired[dict[str, GroupCounts]]
    keeper: str
    records: list[PlannedRecord]
    writes: list[str]
    delivered: NotRequired[list[str]]
    logs: NotRequired[dict[str, LogAddition]]
    history: NotRequired[dict[str, str]]
    slots: NotRequired[dict[str, str]]
    pictures: NotRequired[dict[str, str]]
    family: str


@dataclass(frozen=True)
class CheckLine:
    name: str
    found: int
    expected: int
    faults: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.found == self.expected and not self.faults

    @override
    def __str__(self) -> str:
        return f"{self.name}: {self.found}, expected {self.expected}: {'PASS' if self.passed else 'FAIL'}"


class NoRegistration(Enum):
    UNREGISTERED = auto()


class HistoryComplete(Enum):
    MATCH = auto()


@dataclass(frozen=True)
class MoveContext:
    planned: PlannedRecord
    item: list_records.ListItem
    destination: ListDestination
    members: staff.StaffSnapshot


@dataclass(frozen=True)
class HistoryCheck:
    complete: bool
    link: Path | NoRegistration


@dataclass(frozen=True)
class Comparison[History]:
    missing: History | HistoryComplete
    link: Path | NoRegistration = NoRegistration.UNREGISTERED


@dataclass(frozen=True)
class ItemWrite:
    """Keep the family history and its writer together until the backup completes."""
    save: Callable[[], None]
    summary: str
    paths: tuple[Path, ...] = ()
    delivers: bool = False
    history: str = ""
    log: LogAddition = field(default_factory=lambda: LogAddition(count=0, digest=sha256().hexdigest()))


@final
class FamilyMove:
    """Bind one history type to the reader, comparison, merge and writer of a family."""

    def __init__[History](
        self, *, records: Callable[[obsolete_records.OldRecords], Iterable[tuple[str, Path, bool]]], digest: Callable[[str, Path], str],
        read: Callable[[MoveContext], History],
        compare: Callable[[MoveContext, History], Comparison[History]],
        join: Callable[[History, History], History], save: Callable[[staff.StaffId, str, History], None],
        describe: Callable[[History], str], change_source: Callable[[PlannedRecord], None],
        change_history: Callable[[staff.StaffId, str], None], moved_fields: frozenset[str],
        group: Callable[[list_records.ListItem, str, Path], str] | None = None,
        ledger_groups: Callable[[bool, bool], str] | None = None,
        sends: Callable[[obsolete_records.OldRecords], Iterable[str]] | None = None,
        old_links: Callable[[obsolete_records.OldRecords], dict[str, str]] | None = None,
        checksums: Callable[[], dict[str, str]] = dict,
        verify: Callable[[MoveContext, list_records.ListItem], HistoryCheck] | None = None,
        paths: Callable[[History], tuple[Path, ...]] = lambda _: (),
    ) -> None:
        self.moved_fields = moved_fields
        self.records = records
        self.group = group
        self.ledger_groups = ledger_groups
        self.grouped = group is not None or ledger_groups is not None
        self.sends = sends
        self.old_links = old_links
        self.checksums = checksums
        self.digest = digest
        self.change_source = change_source
        self.change_history = change_history

        def difference(plan: Plan, planned: PlannedRecord, item: list_records.ListItem,
                       members: staff.StaffSnapshot, original: list_records.ListItem) -> Comparison[History]:
            context = MoveContext(planned, item, ListDestination(plan.keeper, item.number), members)
            return compare(context, read(replace(context, item=original)))

        def inspect(plan: Plan, planned: PlannedRecord, item: list_records.ListItem,
                    members: staff.StaffSnapshot, original: list_records.ListItem, *, checking: bool = False) -> HistoryCheck:
            if checking and verify is not None:
                return verify(MoveContext(planned, item, ListDestination(plan.keeper, item.number), members), original)
            result = difference(plan, planned, item, members, original)
            return HistoryCheck(result.missing is HistoryComplete.MATCH, result.link)

        def pending(plan: Plan) -> dict[str, ItemWrite]:
            members = staff.snapshot()
            found: dict[str, History] = {}
            items: dict[str, list_records.ListItem] = {}
            for planned in plan.moved():
                identity = planned["item"]
                if identity == efficiency_move.NEW:
                    continue
                if identity not in items:
                    items[identity] = (plan.items[identity] if isinstance(plan, PreparedItems)
                                       else list_records.load(plan.keeper, identity))
                item = items[identity]
                missing = difference(plan, planned, item, members, item).missing
                if not isinstance(missing, HistoryComplete):
                    found[item.id] = join(found[item.id], missing) if item.id in found else missing
            writes: dict[str, ItemWrite] = {}
            for identity, words in found.items():
                write = ItemWrite(partial(save, plan.keeper, identity, words), describe(words), paths(words))
                if isinstance(words, change_move.ChangeHistory):
                    item = items[identity]
                    result = change_move.apply(item, words, the_list.now())
                    delivers = result.state != item.state
                    entries = result.log[len(item.log):]
                    if delivers:
                        entries = entries[:-1]
                    digest = sha256(the_list.moved_log_lines(entries).encode()).hexdigest()
                    write = replace(write, delivers=delivers, log=LogAddition(count=len(entries), digest=digest),
                                    history=change_move.history_digest(item, result), paths=_question_locks(item))
                writes[identity] = write
            return writes

        self.inspect = inspect
        self.pending = pending


def plan_path(family: Family) -> Path:
    return state_root() / "family-moves" / f"{family}.json"


def _read_map(family: Family, path: Path) -> Plan:
    saved = cast(_PlanFile, json.loads(path.read_text(encoding="utf-8")))
    if saved["family"] != family:
        raise MoveFault(f"{path} is a map for {saved['family']}. Expected {family}.")
    plan = Plan(family, staff.StaffId(saved["keeper"]), tuple(saved["records"]), tuple(saved["writes"]),
                tuple(saved.get("delivered", ())), saved.get("logs", {}), saved.get("history", {}),
                saved.get("slots", {}), saved.get("pictures", {}), saved.get("checksums", {}))
    _unique(plan.records)
    return plan


def read_plan(family: Family) -> Plan:
    return _read_map(family, plan_path(family))


def planned_items(family: Family) -> dict[str, tuple[str, str]]:
    """Index each old key of the saved map by its keeper and item, including stored rows."""
    plan = read_plan(family)
    return {row["key"]: (plan.keeper, row["item"]) for row in plan.records}


def _private_file(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(path, (json.dumps(value, ensure_ascii=False, indent=1) + "\n").encode(), mode=0o600)


def write_map(plan: Plan, path: Path) -> None:
    saved: _PlanFile = {"family": plan.family, "keeper": plan.keeper, "records": list(plan.records),
                        "writes": list(plan.writes)}
    if plan.family is Family.CHANGES:
        saved.update(delivered=list(plan.delivered), logs=plan.logs, history=plan.history,
                     slots=plan.slots, pictures=plan.pictures)
    if plan.checksums:
        saved["checksums"] = plan.checksums
    if FAMILY_MOVES[plan.family].grouped:
        saved["groups"] = group_counts(plan)
    _private_file(path, saved)


def write_plan(plan: Plan) -> None:
    write_map(plan, plan_path(plan.family))


def _unique(records: tuple[PlannedRecord, ...]) -> None:
    duplicates = [key for key, count in Counter(row["key"] for row in records).items() if count > 1]
    if duplicates:
        raise MoveFault("Repeated source keys: " + ", ".join(duplicates))


def _digest_changes(name: str, approved: dict[str, str], current: dict[str, str]) -> Iterable[str]:
    for key in sorted(approved.keys() | current.keys()):
        if approved.get(key) != current.get(key):
            yield f"{key}: {name} changed: {approved.get(key)} -> {current.get(key)}"


def _differences(approved: Plan, current: Plan) -> Iterable[str]:
    if approved.checksums != current.checksums:
        yield "The ledger or the review file changed."
    if approved.keeper != current.keeper:
        yield f"keeper: {approved.keeper} -> {current.keeper}"
    if approved.delivered != current.delivered:
        yield "delivered: the list of Tasks changed"
    for identity in sorted(approved.logs.keys() | current.logs.keys()):
        if approved.logs.get(identity) != current.logs.get(identity):
            yield f"{identity}: planned log additions changed"
    yield from _digest_changes("planned history", approved.history, current.history)
    yield from _digest_changes("delivery slots", approved.slots, current.slots)
    yield from _digest_changes("picture files", approved.pictures, current.pictures)
    old = {row["key"]: row for row in approved.records}
    new = {row["key"]: row for row in current.records}
    for key in sorted(old.keys() - new.keys()):
        yield f"{key} ({old[key]['item']}): removed"
    for key in sorted(new.keys() - old.keys()):
        yield f"{key} ({new[key]['item']}): added"
    for key in sorted(old.keys() & new.keys()):
        # Approval fixes the source digest, item, group and state. The item digest applies only during the stop.
        for name in sorted((old[key].keys() | new[key].keys()) - {"item_digest"}):
            before, after = old[key].get(name), new[key].get(name)
            if before != after:
                yield f"{key} ({old[key]['item']}): {name}: {before} -> {after}"
    for identity in sorted(set(approved.writes) ^ set(current.writes)):
        yield f"{identity}: {'added to' if identity in current.writes else 'removed from'} the writes"


def _question_digest(_: str, path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


@list_records.held_list_items()
def _prepare(family: Family) -> tuple[Plan, dict[str, ItemWrite]]:
    """Find each old record and its item. An open record with no item stops the move."""
    known = obsolete_records.old_records()
    keeper = list_settings.active_keeper()
    if keeper is None:
        raise MoveFault("The List has no active keeper.")
    members = staff.snapshot()
    records: list[PlannedRecord] = []
    lost: list[str] = []
    holders = change_move.link_holders(known.rows.values()) if family is Family.CHANGES else {}
    items: dict[str, list_records.ListItem] = {}
    steps = FAMILY_MOVES[family]
    checksums = steps.checksums()
    for key, path, is_open in steps.records(known):
        item = STORED
        if row := known.targets.get(key):
            item = row.item.id
            if row.keeper != keeper.id:
                lost.append(f"{key}: {item} belongs to {row.keeper}, expected {keeper.id}")
        elif steps.ledger_groups:
            if is_open:
                item = efficiency_move.NEW
        elif not known.sources[key].stored:
            lost.append(f"{key}: no destination")
        if key in holders and holders[key] != item:
            lost.append(f"{key}: ambiguous link. The old form opens {holders[key]} but the map names {item}.")
        planned = PlannedRecord(key=key, path=str(path), digest=steps.digest(key, path), item=item, open=is_open,
                                group="stored" if item == STORED else "history")
        if steps.ledger_groups:
            planned["group"] = steps.ledger_groups(bool(row), is_open)
        if item == efficiency_move.NEW:
            planned["state"] = list_records.ItemState.NEW
            _ = efficiency_move.read(planned)
        if steps.grouped and row:
            store = list_records.item_store(row.keeper)
            raw = store.path(item).read_bytes()
            fields, body = store.parse_text(item, raw.decode())
            snapshot = list_records.read_item(store, item, fields, body)
            if snapshot != row.item:
                raise MoveFault(f"{key}: {item} changed during the destination scan.")
            items[item] = snapshot
            # A List view can show the previous work state for an Answered item.
            state = fields["state"]
            planned["state"] = state
            original = replace(snapshot, state=list_records.ItemState(state)) if state in list_records.ItemState else snapshot
            if steps.group:
                planned["group"] = steps.group(original, key, path)
            if planned["group"] == "earlier open" and state != list_records.ItemState.NEW:
                raise MoveFault(f"{key}: {item} is {state} and holds an earlier edition.")
            if planned["group"] == "earlier open":
                report = list_records.report_with_key(original, key)
                assert isinstance(report, list_records.ListReport)
                planned["report_digest"] = sha256(report.words.encode()).hexdigest()
            planned["item_digest"] = sha256(raw).hexdigest()
        records.append(planned)
    if lost:
        raise MoveFault("\n".join(lost))
    if family is Family.INVESTIGATIONS:
        cards = review_items.investigation_items(members, states=(review_items.ReviewState.OPEN,))
        zone = ZoneInfo("UTC")
        index = the_list.ReviewHandoffIndex.from_records(known.rows.values(), zone)
        visible = {card.key for card in answer_sources.apply_review_handoffs(cards, zone, members=members, index=index)
                   if card.unread_answer and not review_items.on_list(card)}
        for planned in records:
            if planned["key"] in visible:
                planned["unread"] = True
    if sum(row["item"] == efficiency_move.NEW for row in records) > 1:
        raise MoveFault("More than one open efficiency has no item.")
    plan = Plan(family, keeper.id, tuple(records), checksums=checksums)
    _unique(plan.records)
    if steps.grouped:
        plan = PreparedItems(family, keeper.id, plan.records, checksums=checksums, items=items)
    if family is not Family.CHANGES:
        for planned in plan.moved():
            identity = planned["item"]
            if identity == efficiency_move.NEW:
                continue
            inspected = plan.items[identity] if isinstance(plan, PreparedItems) else known.rows[identity].item
            if isinstance(steps.inspect(plan, planned, inspected, members, inspected).link, Path):
                planned["group"] = "registered"
    writes = steps.pending(plan)
    destinations = set(writes)
    if any(row["item"] == efficiency_move.NEW for row in records):
        destinations.add(efficiency_move.NEW)
    plan = Plan(family, plan.keeper, plan.records, tuple(sorted(destinations)), checksums=checksums)
    if family is Family.CHANGES:
        plan = replace(plan, delivered=tuple(key for key in plan.writes if writes[key].delivers),
                       logs={key: writes[key].log for key in plan.writes},
                       history={key: writes[key].history for key in plan.writes},
                       slots={row["key"]: change_move.slot_digest(row["key"], Path(row["path"])) for row in records},
                       pictures=change_move.picture_digests())
    return plan, writes


def make_plan(family: Family) -> Plan:
    return _prepare(family)[0]


def _old_questions(_: obsolete_records.OldRecords) -> Iterable[tuple[str, Path, bool]]:
    docs = Path.home() / "rust/hanadocs"
    for path in sorted([*state_root().glob("*/questions/*.md"), *docs.glob("issues/question-*.md")]):
        record = update_registration.read_question_record(path)
        yield update_registration.staff_question_source_key(record), path, record.status == "open"


def _read_question(context: MoveContext) -> the_list.MovedQuestion:
    record = update_registration.read_question_record(Path(context.planned["path"]))
    original = context.item
    moved = answer_sources.moved_question(record, original, context.destination, context.members,
                                          was_open=context.planned["open"])
    old_record_key = context.planned["key"]
    exchange_key = ("submission/question/" + update_registration.review_submission(record).request_id
                    if "review_submission" in record.item else old_record_key)
    previous = tuple(row for row in original.filed_exchanges if row.source_key == exchange_key)
    raw = replace(record, status="open" if context.planned["open"] else "closed")
    history = answer_sources.source_messages(raw, context.members, previous, original.opened)
    turns = history.turns
    replies = [row for row in moved.exchanges if isinstance(row.answer, list_exchange.ExchangeAnswer)]
    answers = sum(row.answerer is list_exchange.Nate.USER for row in replies)
    if (len(moved.exchanges), len(replies) - answers, answers) != (history.prompts, history.replies, history.answers):
        raise list_records.ListError(f"{original.id}: source counts differ. Expected {history.prompts} prompts, "
                                     + f"{history.replies} replies and {history.answers} answers.")
    rows = {row.exchange_id: row for row in moved.exchanges if row.source_key == exchange_key}
    if len(rows) != len(turns) or len(rows) != len(moved.exchanges):
        raise list_records.ListError(f"{original.id}: the exchange count differs from the source.")
    for turn in turns:
        row = rows.get(turn.identity)
        if (not row or row.question != turn.question or row.asker != turn.asker or row.asked_at != turn.asked_at
                or row.answer != turn.answer or row.answerer != turn.answerer
                or row.direction != turn.direction or row.binding != turn.binding):
            raise list_records.ListError(f"{original.id}: wrong source message for {exchange_key}/{turn.identity}.")
    if context.planned["group"] == "registered" and not moved.registration:
        raise list_records.ListError(f"{original.id}: the map requires a registration.")
    if moved.registration and original.conversation and original.conversation != moved.registration.conversation:
        raise list_records.ListError(f"{original.id}: the existing conversation differs.")
    return replace(moved, exchanges=tuple(row for row in moved.merged(original) if row.source_key == exchange_key))


def _verify_registered(context: MoveContext, record: update_registration.QuestionRecord,
                       exchanges: tuple[list_exchange.FiledExchange, ...]) -> None:
    item = context.item
    expected = the_list.message_conversation(replace(item, conversation=None), context.destination.keeper, source=exchanges)
    if not expected or not item.conversation or not item.question_registration:
        raise list_records.ListError(f"{item.id}: missing registered conversation.")
    expected = expected.cancel_closed(exchanges)
    if list_exchange.encode_conversation(expected) != list_exchange.encode_conversation(item.conversation):
        raise list_records.ListError(f"{item.id}: conversation or turn differs.")
    read = update_registration.read_question_metadata
    if read(item.id, item.question_registration) != read(item.id, update_registration.question_metadata(record)):
        raise list_records.ListError(f"{item.id}: registration differs.")
    path = list_records.item_store(context.destination.keeper).path(item.id)
    restored = update_registration.read_question_record(path)
    if (restored.status != record.status or restored.item.get("question") != record.item.get("question", record.item["text"])
            or restored.asker != record.asker):
        raise list_records.ListError(f"{item.id}: the registered question differs.")
    pairs = restored.item.get("followups", [])
    events = review_events.decode(restored.item.get("review_log", ""))
    positions = restored.item.get("reply_log_positions", {})
    replies = expected.replies()
    asks = [ask for ask in expected.messages if ask.sender is list_exchange.Nate.USER and ask.id in replies]
    if len(pairs) != len(asks):
        raise list_records.ListError(f"{item.id}: wrong registered pair count.")
    for index, (ask, pair) in enumerate(zip(asks, pairs, strict=True)):
        reply = replies[ask.id]
        if (pair["followup"], pair["reply"], pair.get("question_id", "")) != (ask.words, reply.words, ask.source_slot):
            raise list_records.ListError(f"{item.id}: wrong registered pair {index}.")
        if isinstance(reply.time, list_exchange.TimeNotRecorded):
            if "replied_at" in pair or str(index) in positions:
                raise list_records.ListError(f"{item.id}: unexpected registered time for pair {index}.")
            continue
        position = positions.get(str(index), -1)
        author = reply.sender.name if isinstance(reply.sender, list_exchange.RecordedAnswerer) else reply.sender
        if (not 0 <= position < len(events) or events[position].who != author
                or events[position].words != "Answer: " + reply.words or events[position].time != reply.time
                or pair.get("replied_at") != reply.time.isoformat()):
            raise list_records.ListError(f"{item.id}: wrong registered reply {index}.")


def _verify_question(context: MoveContext, original: list_records.ListItem) -> HistoryCheck:
    """Check the original evidence without the writer or its merge."""
    item, planned = context.item, context.planned
    record = replace(update_registration.read_question_record(Path(planned["path"])),
                     status="open" if planned["open"] else "closed")
    submission = "review_submission" in record.item
    key = "submission/question/" + update_registration.review_submission(record).request_id if submission else planned["key"]
    previous = {row.exchange_id: row for row in original.filed_exchanges if row.source_key == key}
    actual = {row.exchange_id: row for row in item.filed_exchanges if row.source_key == key}
    history = answer_sources.source_messages(record, context.members, tuple(previous.values()), original.opened)
    turns = {turn.identity: turn for turn in history.turns}
    if actual.keys() != previous.keys() | turns.keys():
        raise list_records.ListError(f"{item.id}: unexpected or missing exchange for {key}.")
    for identity, row in actual.items():
        old = previous.get(identity)
        turn = turns.get(identity)
        fault = f"{item.id}: different evidence for {key}/{identity}."
        if not turn:
            if not old or list_exchange.encode((old,)) != list_exchange.encode((row,)):
                raise list_records.ListError(fault)
            continue
        source = list_exchange.Source.SCOPED_REPLY if submission else list_exchange.Source.STAFF_QUESTION
        asked = old.asked_at if old and isinstance(turn.asked_at, list_exchange.TimeNotRecorded) else turn.asked_at
        if (row.source != source or row.question != turn.question or row.asker != turn.asker
                or row.direction != turn.direction or str(row.asked_at) != str(asked)):
            raise list_records.ListError(fault)
        if old and isinstance(old.answer, list_exchange.ExchangeAnswer):
            if (not isinstance(row.answer, list_exchange.ExchangeAnswer) or row.answer.text != old.answer.text
                    or old.answer.read is not list_exchange.AnswerRead.UNKNOWN and row.answer.read != old.answer.read
                    or old.answerer != list_exchange.UNRECORDED_ANSWERER and row.answerer != old.answerer
                    or not isinstance(old.answer.time, list_exchange.TimeNotRecorded) and str(row.answer.time) != str(old.answer.time)):
                raise list_records.ListError(fault)
            if isinstance(old.binding, list_exchange.ExchangeBinding):
                binding = old.binding
                if turn.binding.slot_id and not binding.slot_id and not isinstance(binding.question, list_exchange.QuestionSlot):
                    binding = replace(binding, question=replace(binding.question, slot_id=turn.binding.slot_id))
                if row.binding != binding:
                    raise list_records.ListError(fault)
            elif isinstance(turn.answer, list_exchange.ExchangeAnswer) and row.binding != turn.binding:
                raise list_records.ListError(fault)
            if isinstance(turn.answer, list_exchange.ExchangeAnswer) and (
                    row.answer.text != turn.answer.text or turn.answerer != list_exchange.UNRECORDED_ANSWERER
                    and row.answerer != turn.answerer or row.answer.time != turn.answer.time
                    and not isinstance(turn.answer.time, list_exchange.TimeNotRecorded)
                    or old.answer.read is list_exchange.AnswerRead.UNKNOWN and row.answer.read != turn.answer.read):
                raise list_records.ListError(fault)
        elif row.answer != turn.answer or row.answerer != turn.answerer or row.binding != turn.binding:
            raise list_records.ListError(fault)
    if planned["group"] == "registered":
        _verify_registered(context, record, tuple(actual.values()))
        return HistoryCheck(True, update_registration.question_link(record))
    return HistoryCheck(True, NoRegistration.UNREGISTERED)


def _different(item: list_records.ListItem, expected: tuple[list_exchange.FiledExchange, ...]
               ) -> tuple[list_exchange.FiledExchange, ...]:
    """Compare the zone as well as the instant, the direction, the authors and the binding."""
    saved = {(entry.source_key, entry.exchange_id): entry for entry in item.filed_exchanges}
    return tuple(entry for entry in expected if (held := saved.get((entry.source_key, entry.exchange_id))) is None
                 or list_exchange.encode((entry,)) != list_exchange.encode((held,)))


def missing_history(item: list_records.ListItem, record: the_list.MovedQuestion) -> tuple[list_exchange.FiledExchange, ...]:
    return _different(item, record.merged(item))


def _compare_question(context: MoveContext, record: the_list.MovedQuestion) -> Comparison[the_list.MovedQuestion]:
    item = context.item
    missing = _different(item, record.exchanges)
    registration = record.registration
    link: Path | NoRegistration = NoRegistration.UNREGISTERED
    if registration:
        link = update_registration.question_link(registration.record)
        if item.question_registration:
            read = update_registration.read_question_metadata
            expected = update_registration.question_metadata(registration.record)
            if read(item.id, item.question_registration) != read(item.id, expected):
                raise list_records.ListError(f"{item.id}: wrong registration fields.")
            if (not item.conversation or list_exchange.encode_conversation(item.conversation)
                    != list_exchange.encode_conversation(registration.conversation)):
                raise list_records.ListError(f"{item.id}: wrong conversation.")
            registration = None
    elif item.question_registration:
        raise list_records.ListError(f"{item.id}: unexpected registration.")
    return Comparison(the_list.MovedQuestion(missing, registration) if missing or registration else HistoryComplete.MATCH, link)


def _join_questions(before: the_list.MovedQuestion, added: the_list.MovedQuestion) -> the_list.MovedQuestion:
    return the_list.MovedQuestion((*before.exchanges, *added.exchanges), added.registration or before.registration)


def _describe_question(record: the_list.MovedQuestion) -> str:
    return f"{len(record.exchanges)} exchanges{', registration' if record.registration else ''}"


def _change_note_source(planned: PlannedRecord) -> None:
    path = Path(planned["path"])
    _ = path.write_bytes(path.read_bytes() + b"\n")


def _change_question_history(keeper: staff.StaffId, identity: str) -> None:
    store = list_records.item_store(keeper)
    fields, body = store.read(identity)
    store.write(identity, {**fields, "filed_exchanges": "[]"}, body)


def _read_change(context: MoveContext) -> change_move.ChangeHistory:
    row = context.planned
    return change_move.read(row["key"], Path(row["path"]), context.item, context.members)


def _compare_change(context: MoveContext, history: change_move.ChangeHistory) -> Comparison[change_move.ChangeHistory]:
    missing = change_move.missing(context.item, history)
    return Comparison(HistoryComplete.MATCH if isinstance(missing, change_move.HistoryPresent) else missing)


def _verify_change(context: MoveContext, original: list_records.ListItem) -> HistoryCheck:
    row = context.planned
    change_move.verify(row["key"], Path(row["path"]), context.item, original, context.members, grouped=True)
    return HistoryCheck(True, NoRegistration.UNREGISTERED)


def _save_change(keeper: staff.StaffId, identity: str, history: change_move.ChangeHistory) -> None:
    change_move.save(keeper, identity, history, the_list.now())


def _change_row(planned: PlannedRecord) -> None:
    change_move.change_source(Path(planned["path"]), planned["key"])


def _question_locks(item: list_records.ListItem) -> tuple[Path, ...]:
    """Name the lock that a save takes for an item with a registered question."""
    if not item.question_registration:
        return ()
    owner = update_registration.read_question_metadata(item.id, item.question_registration).owner
    return (update_registration.outstanding_path_for_owner(owner).with_suffix(".lock"),)


def investigation_answers(owners: set[staff.StaffId]) -> Iterator[investigation.MovedAnswer]:
    """The map records visibility at the move. The item records which replies remain unread."""
    plan = read_plan(Family.INVESTIGATIONS)
    items: dict[str, list_records.ListItem] = {}
    for row in plan.moved():
        key = row["key"]
        if not row.get("unread") or staff.StaffId(key.split("/")[1]) not in owners:
            continue
        identity = row["item"]
        if identity not in items:
            items[identity] = list_records.load(plan.keeper, identity)
        item = items[identity]
        destination = ListDestination(plan.keeper, item.number)
        record = investigation.item_record(item, destination, key, read_proof=False)
        origin = record.submission
        source = (f"submission/{record.kind}/{origin.request_id}"
                  if isinstance(origin, new_item_dialog.ReviewSubmission) else key)
        replies = frozenset(reply for reply in list_records.unread_answer_ids(item)
                            if isinstance(reply, list_records.ReturnedAnswerId) and reply.source_key == source)
        # Keep the title and command of the source card even on a Closed item.
        card = replace(record, state=investigation.InvestigationState.ANSWER_READY,
                       list_destination=investigation.NoListDestination.ABSENT)
        yield investigation.MovedAnswer(card, Path(row["path"]), destination, replies)


def investigation_destination(key: str) -> ListDestination | investigation.NoListDestination:
    plan = read_plan(Family.INVESTIGATIONS)
    for row in plan.records:
        if row["key"] == key and row["item"]:
            return ListDestination(plan.keeper, int(row["item"][1:]))
    return investigation.NoListDestination.ABSENT


def _investigation_digest(key: str, path: Path) -> str:
    return obsolete_records.OldSource("investigation", path).digest(key)


def _check_source_words(path: Path, report: list_records.ListReport, details: investigation.MovedInvestigationDetails) -> None:
    """Read the old body and all events independently of the investigation reader."""
    note = issues.located_numbered_note(path.read_bytes().decode())
    fields = note.decoded_fields()
    mapped = {"owner", "id", "kind", "purpose", "state", "title", "filed", "answered", "read", "waiting_why",
              "question_length", "review_log", "review_submission", "list_destination", "review_presence",
              "list_move", "list_move_destination", "cli_output"}
    if unknown := fields.keys() - mapped:
        raise MoveFault(f"{path}: fields without a destination: {sorted(unknown)}")
    length = int(fields["question_length"])
    answer = note.body[length:].removeprefix(investigation.ANSWER_SECTION)
    if details.get("original_question", report.words) != note.body[:length] or details.get("answer") != answer:
        raise MoveFault(f"{path}: missing question or answer.")
    for name in ("waiting_why", "title", "filed", "answered", "read", "cli_output"):
        if details.get(name) != fields.get(name, ""):
            raise MoveFault(f"{path}: missing {name}.")
    events = cast(list[review_events.StoredReviewLog], json.loads(fields.get("review_log") or "[]"))
    if (any(set(event) - {"time", "who", "words", "feedback_request_id"} for event in events)
            or review_events.rows(review_events.from_rows(events)) != details.get("review_log")):
        raise MoveFault(f"{path}: incomplete prompts, replies or verdicts.")
    if raw := fields.get("review_submission"):
        submission = new_item_dialog.read_submission(cast(object, json.loads(raw)))
        if json.dumps(new_item_dialog.stored_submission(submission), sort_keys=True) != json.dumps(
                details.get("review_submission"), sort_keys=True):
            raise MoveFault(f"{path}: incomplete submission.")


def _read_investigation(context: MoveContext) -> the_list.MovedInvestigations:
    path = Path(context.planned["path"])
    record = investigation.move_source(path)
    key = investigation.investigation_record_key(record)
    if key != context.planned["key"] or isinstance(record.list_move, investigation.PendingListMove):
        raise MoveFault(f"{path}: the identity changed or a filing is incomplete.")
    kind = the_list.investigation_report_kind(record)
    if not isinstance(kind, list_records.ReportKind):
        kind = (list_records.ReportKind.BUG if record.kind is investigation.InvestigationKind.BUG
                else list_records.ReportKind.INVESTIGATION)
    original = context.item
    report = next((r for r in list_records.item_reports(original) if key in (r.evidence_key, r.original_evidence_key)), None)
    added: tuple[list_records.ListReport, ...] = ()
    if report is None:
        report = the_list.report_from_investigation(record, kind, key)
        added = (report,)
    details = investigation.history_fields(record, report)
    _check_source_words(path, report, details)
    origin = record.submission
    source = (f"submission/{record.kind}/{origin.request_id}"
              if isinstance(origin, new_item_dialog.ReviewSubmission) else key)
    saved = tuple(entry for entry in original.filed_exchanges if entry.source_key == source)
    zone = ZoneInfo("UTC")
    card = review_items.investigation_item(record, context.members, path, zone=zone)
    accepted = answer_sources.ExchangeVerifier(card, zone, context.members, saved).resolve(source, (context.destination,))
    if accepted.conflicting_ids:
        raise MoveFault(f"{key}: conflicting replies on {original.id}.")
    existing = {entry.exchange_id: entry for entry in saved}
    exchanges: list[list_exchange.FiledExchange] = []
    for exchange in accepted:
        if previous := existing.get(exchange.exchange_id):
            if previous.question != exchange.question or (
                    isinstance(previous.answer, list_exchange.ExchangeAnswer)
                    and isinstance(exchange.answer, list_exchange.ExchangeAnswer)
                    and previous.answer.text != exchange.answer.text):
                raise MoveFault(f"{key}: conflicting exchange on {original.id}.")
        else:
            exchanges.append(list_exchange.FiledExchange.from_exchange(exchange))
    unread = tuple(entry for entry in exchanges if context.planned.get("unread")
                   and isinstance(entry.answer, list_exchange.ExchangeAnswer)
                   and entry.answer.read is list_exchange.AnswerRead.UNREAD)
    return the_list.MovedInvestigations(added, {key: details}, tuple(exchanges), unread)


def _compare_investigation(context: MoveContext, history: the_list.MovedInvestigations
                           ) -> Comparison[the_list.MovedInvestigations]:
    key = context.planned["key"]
    if key in context.item.record_details:
        if context.item.record_details[key] != history.details[key] or history.reports or history.exchanges:
            raise MoveFault(f"{key}: the item already has different investigation history.")
        return Comparison(HistoryComplete.MATCH)
    return Comparison(history)


def _join_investigations(before: the_list.MovedInvestigations, added: the_list.MovedInvestigations
                         ) -> the_list.MovedInvestigations:
    return the_list.MovedInvestigations(before.reports + added.reports, before.details | added.details,
                                        before.exchanges + added.exchanges, before.unread + added.unread)


def _verify_investigation(context: MoveContext, original: list_records.ListItem) -> HistoryCheck:
    history = _read_investigation(replace(context, item=original))
    item = context.item
    key = context.planned["key"]
    try:
        _ = investigation.item_record(item, context.destination, key, read_proof=False)
    except (KeyError, TypeError, ValueError, AttributeError):
        return HistoryCheck(False, NoRegistration.UNREGISTERED)
    details = cast(investigation.MovedInvestigationDetails, item.record_details[key])
    complete = (details.get("at_move", details) == history.details[key]
                and all(report in list_records.item_reports(item) for report in list_records.item_reports(history.merged(original)))
                and all(entry in item.filed_exchanges for entry in (*original.filed_exchanges, *history.exchanges))
                and all(item.record_details.get(k) == v for k, v in original.record_details.items()))
    if context.planned.get("unread") and admission.is_stopped():
        unread = list_records.unread_answer_ids(item)
        complete = complete and bool(history.unread) and all(
            list_records.ReturnedAnswerId(entry.source_key, entry.exchange_id) in unread for entry in history.unread)
    return HistoryCheck(complete, NoRegistration.UNREGISTERED)


def _describe_investigations(history: the_list.MovedInvestigations) -> str:
    return f"{len(history.details)} investigations, {len(history.reports)} reports, {len(history.exchanges)} exchanges"


def _change_investigation_history(keeper: staff.StaffId, identity: str) -> None:
    store = list_records.item_store(keeper)
    fields, body = store.read(identity)
    store.write(identity, {**fields, "record_details": "{}"}, body)


def _question_paths(history: the_list.MovedQuestion) -> tuple[Path, ...]:
    receipts = {state_root() / ".list-exchanges" / (sha256(row.source_key.encode()).hexdigest() + ".saved")
                for row in history.exchanges}
    paths = [path for path in receipts if path.is_file()]
    if history.registration:
        record = history.registration.record
        paths.append(update_registration.question_link(record))
        paths.append(update_registration.outstanding_path_for_owner(record.owner).with_suffix(".lock"))
    return tuple(paths)


FAMILY_MOVES = {
    Family.CHANGES: FamilyMove(
        moved_fields=change_move.MOVED_FIELDS, records=lambda _: change_move.records(), digest=change_move.digest,
        read=_read_change, compare=_compare_change, verify=_verify_change, join=change_move.join, save=_save_change,
        describe=lambda history: f"{len(history.changes)} changes",
        change_source=_change_row, change_history=change_move.change_history),
    Family.EFFICIENCY: FamilyMove(
        moved_fields=efficiency_move.MOVED_FIELDS, ledger_groups=efficiency_move.group, sends=efficiency_move.saved_sends,
        records=lambda _: efficiency_move.records(), digest=efficiency_move.digest, checksums=efficiency_move.checksums,
        read=lambda context: efficiency_move.read(context.planned),
        compare=lambda context, rows: Comparison(HistoryComplete.MATCH if efficiency_move.compare(context.item, rows) else rows),
        join=efficiency_move.join, save=efficiency_move.save, describe=efficiency_move.describe,
        verify=lambda context, old: HistoryCheck(efficiency_move.verify(context.planned, old, context.item), NoRegistration.UNREGISTERED),
        change_source=efficiency_move.change_source, change_history=efficiency_move.change_history),
    Family.PROPOSALS: FamilyMove(
        group=proposal_move.group, sends=proposal_move.saved_sends, old_links=proposal_move.old_links,
        moved_fields=proposal_move.MOVED_FIELDS,
        records=lambda _: proposal_move.records(), digest=proposal_move.digest,
        read=lambda context: proposal_move.read(context.planned, context.item),
        compare=lambda context, rows: Comparison(HistoryComplete.MATCH if proposal_move.compare(context.item, rows) else rows),
        join=proposal_move.join, save=proposal_move.save, describe=proposal_move.describe,
        verify=lambda context, old: HistoryCheck(proposal_move.verify(context.planned, old, context.item), NoRegistration.UNREGISTERED),
        change_source=proposal_move.change_source, change_history=proposal_move.change_history),
    Family.INVESTIGATIONS: FamilyMove(
        moved_fields=the_list.INVESTIGATION_FIELDS, records=lambda known: known.investigations, digest=_investigation_digest,
        read=_read_investigation, compare=_compare_investigation, verify=_verify_investigation,
        join=_join_investigations, save=the_list.save_moved_investigations, describe=_describe_investigations,
        change_source=_change_note_source, change_history=_change_investigation_history),
    Family.QUESTIONS: FamilyMove(
        moved_fields=frozenset(("filed_exchanges", "question_registration", "conversation")),
        records=_old_questions, digest=_question_digest, read=_read_question, compare=_compare_question, verify=_verify_question,
        join=_join_questions, save=the_list.save_moved_history, describe=_describe_question, paths=_question_paths,
        change_source=_change_note_source, change_history=_change_question_history),
}


def missing_words(plan: Plan) -> dict[str, ItemWrite]:
    """Prepare one write for each item that lacks history."""
    return FAMILY_MOVES[plan.family].pending(plan)


type Inventory = dict[str, dict[str, str]]


def inventory_path(family: Family) -> Path:
    return plan_path(family).with_suffix(".inventory.json")


def report_path(family: Family) -> Path:
    return plan_path(family).with_suffix(".report.json")


def inventory(plan: Plan) -> Inventory:
    """Keep every field, including the original history for the private report."""
    store = list_records.item_store(plan.keeper)
    members = staff.authority_snapshot()
    found: Inventory = {}
    if old_links := FAMILY_MOVES[plan.family].old_links:
        found["$old_proposal_links"] = old_links(obsolete_records.old_records())
    queued: dict[staff.StaffId, list[list_records.ListItem]] = {}
    for path in store.folder().glob("L*.md"):
        fields, body = store.parse_text(path.stem, path.read_bytes().decode())
        found[path.stem] = {**fields, "$body": body}
        if plan.family is Family.QUESTIONS and path.stem in plan.writes:
            exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
            destination = ListDestination(plan.keeper, int(path.stem[1:]))
            confirmed = sorted((key, row.exchange_id) for key in {entry.source_key for entry in exchanges}
                               for row in the_list.confirmed_exchanges(key, destination,
                                   (entry for entry in exchanges if entry.source_key == key)))
            found[path.stem]["$confirmed"] = json.dumps(confirmed)
        if fields.get("state") == list_records.ItemState.QUEUED:
            item = list_records.read_item(store, path.stem, fields, body)
            if not isinstance(item.owner, list_records.UnassignedOwner):
                queued.setdefault(item.owner, []).append(item)
    for owner, items in queued.items():
        for row in the_list.owner_queue(owner, items, members):
            found[row.item.id]["$place"] = str(row.place)
    unit = Path(os.environ.get("UNIT_QUEUE_STATE_DIR", "~/.local/state/unit-queue")).expanduser()
    for path in (*state_root().glob("*/queue.json"), *unit.glob("*.json"),
                 *(store.folder() / list_settings.SOURCES_FOLDER).glob("*.json")):
        found[str(path)] = {"queue": path.read_bytes().decode()}
    for member in (*members.rows, *members.retired_producers):
        if isinstance(top := member.top_item, staff.TopItem):
            found[f"priority/{member.id}"] = {"item": str(top.number), "revision": top.revision}
    return found


def _expected_answer_logs(plan: Plan, before: Inventory) -> Inventory:
    """Compute the allowed log suffix from the original records and their verified exchanges."""
    store = list_records.item_store(plan.keeper)
    members = staff.snapshot()
    returns: dict[str, list[list_records.ItemChange]] = {}
    originals: dict[str, list_records.ListItem] = {}
    for row in plan.moved():
        if not row.get("unread") or row["item"] not in plan.writes:
            continue
        identity = row["item"]
        old = before[identity]
        fields = {name: value for name, value in old.items() if not name.startswith("$")}
        item = list_records.read_item(store, identity, fields, old["$body"])
        originals[identity] = item
        context = MoveContext(row, item, ListDestination(plan.keeper, item.number), members)
        for entry in _read_investigation(context).unread:
            answer = entry.answer
            if isinstance(answer, list_exchange.ExchangeAnswer) and isinstance(answer.time, datetime):
                author = entry.answerer
                source = author.name if isinstance(author, list_exchange.RecordedAnswerer) else author
                key = list_records.ReturnedAnswerId(entry.source_key, entry.exchange_id)
                returns.setdefault(identity, []).append(list_records.ItemChange(
                    answer.time, list_records.ReturnedAnswer(key, answer.text), source))
    expected: Inventory = {}
    for identity, entries in returns.items():
        item = originals[identity]
        entries.sort(key=lambda entry: entry.time)
        latest = entries[-1].time
        since = latest
        if item.state is not list_records.ItemState.CLOSED and isinstance(item.unread_since, datetime):
            since = max(item.unread_since, latest)
        fields = before[identity].copy()
        fields["$body"] = the_list.append_answer_log(fields["$body"], entries)
        if since != item.unread_since:
            fields["unread_since"] = list_records.time_text(since)
        if max(item.updated, latest) != item.updated:
            fields["updated"] = list_records.time_text(latest)
        expected[identity] = fields
    return expected


def _inventory_check(plan: Plan, before: Inventory, after: Inventory) -> CheckLine:
    faults: list[str] = []
    expected = _expected_answer_logs(plan, before) if plan.family is Family.INVESTIGATIONS else {}
    for identity in sorted(before.keys() ^ after.keys()):
        faults.append(f"{identity}: {'added' if identity in after else 'missing'}")
    writes = set(plan.writes)
    for identity in sorted(before.keys() & after.keys()):
        old, new = expected.get(identity, before[identity]), after[identity]
        fields = old.keys() | new.keys()
        if identity in writes:
            if plan.family is Family.QUESTIONS and not any(
                    row["item"] == identity and row["group"] == "registered" for row in plan.records):
                fields.discard("filed_exchanges")
            else:
                fields -= FAMILY_MOVES[plan.family].moved_fields
                if plan.family is Family.CHANGES:
                    delivered = identity in plan.delivered
                    if delivered:
                        if new.get("marks", "[]") != "[]" or new.get("needs_me_sentence"):
                            faults.append(f"{identity}: delivery kept marks")
                    else:
                        fields.update(("marks", "needs_me_sentence"))
                        fields.update(("state", "eta", "eta_kind", "next_step_length"))
                    addition = plan.logs.get(identity)
                    if not addition or not change_move.body_matches(old, new, delivered, addition["count"], addition["digest"]):
                        faults.append(f"{identity}: changed $body")
                    fields.discard("$body")
        changed = sorted(name for name in fields if old.get(name) != new.get(name))
        if changed:
            faults.append(f"{identity}: changed {', '.join(changed)}")
    return _line("inventory check", len(before), faults)


def _report(plan: Plan, before: Inventory, after: Inventory) -> None:
    def values(fields: dict[str, str]) -> dict[str, object]:
        result: dict[str, object] = {key: fields.get(key) for key in ("state", "owner", "producer", "updated")}
        result["place"] = fields.get("$place")
        for name in ("filed_exchanges", "conversation", "question_registration", "marks"):
            result[name] = json.loads(fields[name]) if fields.get(name) else None
        for name in FAMILY_MOVES[plan.family].moved_fields - result.keys():
            result[name] = fields.get(name)
        return result

    path = report_path(plan.family)
    report: dict[str, object] = {identity: {"before": values(before[identity]), "after": values(after.get(identity, {}))}
                                 for identity in plan.writes}
    if FAMILY_MOVES[plan.family].grouped:
        report["groups"] = group_counts(plan)
    _private_file(path, report)
    print(f"Private report: {path}")


def route_matches(plan: Plan) -> bool:
    active = list_settings.active_keeper()
    return active is not None and active.id == plan.keeper and list_settings.is_moved(plan.family)


def check(family: Family, *, before_route: bool = False) -> list[CheckLine]:
    """Compare the live records with the saved plan. Change nothing."""
    plan = read_plan(family)
    known = obsolete_records.old_records()
    members = staff.snapshot()
    try:
        before = cast(Inventory, json.loads(inventory_path(family).read_bytes()))
    except (OSError, ValueError) as error:
        return [_line("inventory check", 1, [f"Cannot read the original inventory: {error}"])]
    store = list_records.item_store(plan.keeper)
    source_faults: list[str] = []
    destination_faults: list[str] = []
    history_faults: list[str] = []
    link_faults: list[str] = []
    registered = 0
    route_faults: list[str] = []
    steps = FAMILY_MOVES[family]
    if plan.checksums != steps.checksums():
        source_faults.append("The ledger or the review file changed.")
    if old_links := steps.old_links:
        links = before["$old_proposal_links"]
        registered = len(links)
        current_links = old_links(known)
        link_faults.extend(key for key, target in links.items() if current_links.get(key) != target)
    if family is Family.QUESTIONS:
        destinations = {f"{plan.keeper}/{row['item']}.md" for row in plan.moved() if row["group"] == "registered"}
        mapped = {f"{plan.keeper}/{row['item']}.md" for row in plan.moved()}
        for number in (state_root() / "list-question-links").glob("*/Q*"):
            if number.is_file() and number.read_text().strip() in mapped - destinations:
                link_faults.append(f"{number} names an item without a registration.")
    sources = tuple(FAMILY_MOVES[family].records(known))
    current = Counter(key for key, _, _ in sources)
    locations = {key: (path, is_open) for key, path, is_open in sources}
    expected_keys = Counter(row["key"] for row in plan.records)
    for key in (current - expected_keys).elements():
        source_faults.append(f"{key}: added or repeated source")
    originals: dict[str, list_records.ListItem] = {}
    holders = change_move.link_holders(known.rows.values()) if family is Family.CHANGES else {}
    changes: dict[str, set[str]] = {}
    released = False
    if family is Family.CHANGES and list_settings.is_moved(family):
        active_stop = admission.read()
        released = not (active_stop and active_stop.name == f"move of the {family}"
                        and active_stop.state is not admission.StopState.RELEASED)
        if released:
            released_changes: dict[str, change_move.ReleasedChange] = {}
            for record in plan.records:
                source = known.sources.get(record["key"])
                released_changes[record["key"]] = change_move.ReleasedChange(
                    Path(record["path"]), record["item"], bool(source), bool(source and source.stored))
            change_move.verify_released(plan.keeper, released_changes, plan.writes, known.rows, known.targets,
                                        before, report_path(family), members, destination_faults, history_faults, route_faults)
    for planned in plan.records:
        path = Path(planned["path"])
        if not path.is_file() or planned["key"] not in current:
            source_faults.append(f"{planned['key']}: the old file is absent")
        elif family is Family.CHANGES and locations[planned["key"]] != (path, planned["open"]):
            source_faults.append(f"{planned['key']}: the table or review state changed")
        elif FAMILY_MOVES[family].digest(planned["key"], path) != planned["digest"]:
            source_faults.append(f"{planned['key']}: the old file changed")
        if released:
            continue
        target = known.targets.get(planned["key"])
        opened = target.item.id if target else STORED
        if (holder := holders.get(planned["key"])) and holder != opened:
            route_faults.append(f"{planned['key']}: ambiguous link. The old form opens {holder} but the map names {opened}.")
        if opened != planned["item"] or target and target.keeper != plan.keeper:
            route_faults.append(f"{planned['key']}: opens {opened or 'no item'}, not {planned['item'] or 'the stored record'}")
        if planned["item"] == STORED:
            source = known.sources.get(planned["key"])
            if family is Family.CHANGES and (not source or not source.stored):
                route_faults.append(f"{planned['key']}: no stored source")
            continue
        row = known.rows.get(planned["item"])
        if row is None:
            destination_faults.append(f"{planned['key']}: {planned['item']} is absent")
            history_faults.append(f"{planned['key']}: {planned['item']} is absent")
        elif path.is_file():
            saved = before.get(row.item.id)
            if not saved or "$body" not in saved:
                history_faults.append(f"{planned['key']}: {row.item.id} has no original inventory entry")
                continue
            if row.item.id not in originals:
                fields = {name: value for name, value in saved.items() if not name.startswith("$")}
                originals[row.item.id] = list_records.read_item(store, row.item.id, fields, saved["$body"])
            original = originals[row.item.id]
            if family is Family.CHANGES:
                changes.setdefault(row.item.id, set()).add(planned["key"])
            try:
                comparison = FAMILY_MOVES[family].inspect(plan, planned, row.item, members, original, checking=True)
            except (OSError, ValueError, update_registration.RegistrationFailure) as error:
                history_faults.append(f"{planned['key']}: {error}")
                continue
            if not comparison.complete:
                history_faults.append(f"{planned['key']}: {planned['item']} does not hold the same history")
            if isinstance(link := comparison.link, Path):
                registered += 1
                expected = f"{plan.keeper}/{planned['item']}.md"
                if not link.is_file() or link.read_bytes().strip() != expected.encode():
                    link_faults.append(f"{planned['key']}: {link} must name {expected}")
    for identity, keys in changes.items():
        try:
            change_move.verify_item(known.rows[identity].item, originals[identity], keys, identity in plan.delivered)
        except list_records.ListError as error:
            history_faults.append(str(error))
    stop = admission.read()
    stopped = stop and stop.name == f"move of the {family}" and stop.state is not admission.StopState.RELEASED
    if stopped and family is Family.CHANGES:
        slots = {key: change_move.slot_digest(key, path) for key, path, _ in sources}
        source_faults.extend(_digest_changes("delivery slots", plan.slots, slots))
        source_faults.extend(_digest_changes("picture files", plan.pictures, change_move.picture_digests()))
    active = list_settings.active_keeper()
    if active is None or active.id != plan.keeper:
        route_faults.append("The active keeper differs from the map.")
    elif before_route and list_settings.is_moved(family):
        route_faults.append("The route changed before release.")
    elif not stopped and not route_matches(plan):
        route_faults.append(f"The active List does not use the moved route for {family}.")
    total, moved = len(plan.records), len(plan.moved())
    lines = [_line("source count", total, source_faults), _line("destination count", moved, destination_faults),
            _line("history check", moved, history_faults), _line("number link check", registered, link_faults),
            _line("route check", total, route_faults)]
    if steps.sends:
        sends = list(steps.sends(known))
        faults: list[str] = []
        for key in sends:
            try:
                destination = proposal_issue.proposal_destination(key)
            except (OSError, ValueError) as error:
                faults.append(f"{key}: {error}")
                continue
            if destination.keeper != plan.keeper:
                faults.append(f"{key}: no destination for the saved send")
        lines.append(_line("saved sends", len(sends), faults))
    if stopped:
        after = inventory(plan)
        lines.append(_inventory_check(plan, before, after))
        if before_route:
            _report(plan, before, after)
    return lines


def _line(name: str, expected: int, faults: list[str]) -> CheckLine:
    return CheckLine(name, max(0, expected - len(faults)), expected, tuple(faults))


def show_check(family: Family, *, before_route: bool = False) -> bool:
    try:
        lines = check(family, before_route=before_route)
    except (OSError, ValueError, KeyError, update_registration.RegistrationFailure) as error:
        print(f"FAIL the check could not read the move: {error}")
        return False
    for line in lines:
        print(line)
        for fault in line.faults:
            print(f"  {fault}")
    print("Open these old links. Each one must open its item:")
    review = change_page.console_url() + "review.html?show=all#jump="
    for planned in read_plan(family).moved()[-SHOWN_LINKS:]:
        print(f"  {planned['item']}: {review}{quote(planned['key'], safe='')}")
    passed = all(line.passed for line in lines)
    print("PASS" if passed else "FAIL")
    return passed


def backup_files(family: Family) -> list[Path]:
    files = [plan_path(family), inventory_path(family), report_path(family)]
    # The List backup includes the items. The efficiency move also advances the counter.
    if family is Family.EFFICIENCY and (keeper := list_settings.active_keeper()):
        files.append(list_records.item_store(keeper.id).counter_path())
    return files


def with_new_items(plan: Plan, words: dict[str, ItemWrite]) -> tuple[Plan, Inventory]:
    """Give each planned new item its number, its write and its expected text. This writes nothing."""
    created: Inventory = {}
    records: list[PlannedRecord] = []
    for row in plan.records:
        if row["item"] == efficiency_move.NEW:
            identity, expected, create = efficiency_move.prepare_new(plan.keeper, row)
            row = row.copy()
            row["item"] = identity
            created[identity] = {**expected.fields, "$body": expected.body}
            words[identity] = ItemWrite(create, "new item", (list_records.item_store(plan.keeper).counter_path(),))
        records.append(row)
    return replace(plan, records=tuple(records), writes=tuple(sorted(words))), created


def move(family: Family, approved_map: Path) -> bool:
    """Move the family in one List stop. A failed check gives back the old data and releases the List."""
    approved = _read_map(family, approved_map)

    def checked_plan() -> tuple[Plan, dict[str, ItemWrite]]:
        if list_settings.is_moved(family):
            raise MoveFault(f"The {family} moved before. Use check.")
        plan, words = _prepare(family)
        if differences := list(_differences(approved, plan)):
            raise MoveFault("The approved map differs:\n" + "\n".join(differences))
        return plan, words

    _ = checked_plan()
    with list_stop.list_stop(f"move of the {family}") as stop:
        plan, words = checked_plan()
        before = inventory(plan)
        stop.back_up(backup_files(family))
        steps = FAMILY_MOVES[family]
        if steps.grouped:
            if steps.checksums() != plan.checksums:
                raise MoveFault("The ledger or the review file changed during the stop.")
            store = list_records.item_store(plan.keeper)
            current = {key: steps.digest(key, path) for key, path, _ in steps.records(obsolete_records.old_records())}
            if added := current.keys() - {row["key"] for row in approved.records}:
                raise MoveFault(f"New {family} sources: {sorted(added)}")
            for row in plan.records:
                if current.get(row["key"]) != row["digest"]:
                    raise MoveFault(f"{row['key']}: the source changed after approval.")
                if row["item"] not in (STORED, efficiency_move.NEW):
                    path = store.path(row["item"])
                    if sha256(path.read_bytes()).hexdigest() != row.get("item_digest"):
                        raise MoveFault(f"{row['key']}: {row['item']} changed during the stop.")
        plan, created = with_new_items(plan, words)
        before.update(created)
        stop.start_change()
        _private_file(inventory_path(family), before)
        write_plan(plan)
        for identity, record in words.items():
            record.save()
            print(f"{identity}: {record.summary}")
        stop.start_check()
        if not show_check(family, before_route=True):
            return False
        stop.switch()
    print(f"The List stays stopped. Release it with scripts/lib/py scripts/production/family_move.py release {family}")
    print("Or restore the old data with scripts/lib/py scripts/list_stop/list_stop.py recover")
    return True


def release(family: Family) -> bool:
    """Keep the stop on failure. A retry can finish after the route write."""
    with list_stop.saved_stop() as stop:
        if stop.record.name != f"move of the {family}" or stop.record.state is not admission.StopState.SWITCHED:
            raise MoveFault(f"FAIL no completed move of the {family} awaits release.")
        if not show_check(family):
            return False
        plan = read_plan(family)
        if not list_settings.is_moved(family):
            list_settings.write_routes(list_records.folder(plan.keeper), {family: Route.MOVED})
        if not route_matches(plan):
            print(f"FAIL the active List does not use the moved route for {family}")
            return False
        change_move.mark_seen(plan.keeper, plan.delivered)
        stop.release()
    print(f"PASS released {family} with the moved route")
    return True


def map_summary(plan: Plan) -> str:
    """Name the size of the map and each item that the move makes."""
    new = [row["key"] for row in plan.records if row["item"] == "new"]
    items = {row["item"] for row in plan.moved() if row["item"] != "new"}
    return (f"{len(plan.records)} lines, {len(items) + len(new)} destinations, {len(new)} new items"
            + (": " + ", ".join(new) if new else ""))


def show_plan(family: Family) -> None:
    plan, writes = _prepare(family)
    items = Counter(planned["item"] for planned in plan.moved())
    print(f"{len(plan.records)} old records, {len(plan.moved())} with an item, {len(items)} items")
    if family is Family.CHANGES:
        print(f"{len(plan.writes)} writes, {len(plan.delivered)} Delivered, {len(plan.records) - len(plan.moved())} stored")
        print(change_move.picture_summary())
    if FAMILY_MOVES[family].grouped:
        print(json.dumps(group_counts(plan), ensure_ascii=False, indent=2))
    for identity, record in writes.items():
        print(f"{identity}: {record.summary}")


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "map", "move", "check", "release"):
        command = commands.add_parser(name)
        _ = command.add_argument("family", choices=[str(family) for family in FAMILY_MOVES])
        if name in ("map", "move"):
            _ = command.add_argument("--out" if name == "map" else "--map", dest="path", type=Path, required=True)
    options = parser.parse_args(arguments)
    family = Family(cast(str, options.family))
    try:
        match cast(str, options.command):
            case "plan":
                show_plan(family)
                return 0
            case "map":
                plan = make_plan(family)
                write_map(plan, cast(Path, options.path))
                print(map_summary(plan))
                if FAMILY_MOVES[family].grouped:
                    print(json.dumps(group_counts(plan), ensure_ascii=False, indent=2))
                return 0
            case "release":
                return 0 if release(family) else 1
            case "move":
                return 0 if move(family, cast(Path, options.path)) else 1
            case _:
                return 0 if show_check(family) else 1
    except (OSError, ValueError, KeyError, update_registration.RegistrationFailure) as error:
        print(f"family_move: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
