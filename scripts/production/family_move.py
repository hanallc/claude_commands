"""Move one record family of the old Review into its List items, and check the result (List 1103 step 14).

Run ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move.py with one of these commands:

plan FAMILY    show the counts and the items that get words; change nothing
move FAMILY    stop the List, move the family, check it and set its route; the List stays stopped until a person releases it
check FAMILY   check the sources, destinations, history, question number links and routes

A move keeps each old file as it is. The saved plan holds the checksum and the destination of each old record,
so each later check compares the live records with the records at the time of the move.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TypedDict, cast, final, override
from urllib.parse import quote

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.showrunner_state import state_root
from scripts.list_stop import list_stop
from scripts.production import list_exchange, list_records, list_settings, obsolete_records, staff, the_list, update_registration
from scripts.production.list_destination import ListDestination
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_page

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


@dataclass(frozen=True)
class Plan:
    """The old records of a family at the time of the move."""
    family: Family
    keeper: staff.StaffId
    records: tuple[PlannedRecord, ...]

    def moved(self) -> tuple[PlannedRecord, ...]:
        return tuple(record for record in self.records if record["item"] != STORED)


class _PlanFile(TypedDict):
    keeper: str
    records: list[PlannedRecord]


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


@final
class FamilyMove:
    """Bind one history type to the reader, comparison, merge and writer of a family."""

    def __init__[History](
        self, *, records: Callable[[], Iterable[tuple[str, Path, bool]]], digest: Callable[[str, Path], str],
        read: Callable[[MoveContext], History],
        compare: Callable[[MoveContext, History], Comparison[History]],
        join: Callable[[History, History], History], save: Callable[[staff.StaffId, str, History], None],
        describe: Callable[[History], str], change_source: Callable[[PlannedRecord], None],
        change_history: Callable[[staff.StaffId, str], None],
    ) -> None:
        self.records = records
        self.digest = digest
        self.change_source = change_source
        self.change_history = change_history

        def difference(plan: Plan, planned: PlannedRecord, item: list_records.ListItem,
                       members: staff.StaffSnapshot) -> Comparison[History]:
            context = MoveContext(planned, item, ListDestination(plan.keeper, item.number), members)
            return compare(context, read(context))

        def inspect(plan: Plan, planned: PlannedRecord, item: list_records.ListItem,
                    members: staff.StaffSnapshot) -> HistoryCheck:
            result = difference(plan, planned, item, members)
            return HistoryCheck(result.missing is HistoryComplete.MATCH, result.link)

        def pending(plan: Plan) -> dict[str, ItemWrite]:
            members = staff.snapshot()
            found: dict[str, History] = {}
            for planned in plan.moved():
                item = list_records.load(plan.keeper, planned["item"])
                missing = difference(plan, planned, item, members).missing
                if not isinstance(missing, HistoryComplete):
                    found[item.id] = join(found[item.id], missing) if item.id in found else missing
            return {identity: ItemWrite(partial(save, plan.keeper, identity, words), describe(words))
                    for identity, words in found.items()}

        self.inspect = inspect
        self.pending = pending


def plan_path(family: Family) -> Path:
    return state_root() / "family-moves" / f"{family}.json"


def read_plan(family: Family) -> Plan:
    try:
        saved = cast(_PlanFile, json.loads(plan_path(family).read_text(encoding="utf-8")))
    except FileNotFoundError as error:
        raise MoveFault(f"The {family} did not move: {plan_path(family)} is absent.") from error
    return Plan(family, staff.StaffId(saved["keeper"]), tuple(saved["records"]))


def write_plan(plan: Plan) -> None:
    saved: _PlanFile = {"keeper": plan.keeper, "records": list(plan.records)}
    path = plan_path(plan.family)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(saved, ensure_ascii=False, indent=0) + "\n", new_file_mode=0o600)


def _question_digest(_: str, path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def make_plan(family: Family) -> Plan:
    """Find each old record and its item. An open record with no item stops the move."""
    known = obsolete_records.old_records()
    keepers: set[staff.StaffId] = set()
    records: list[PlannedRecord] = []
    lost: list[str] = []
    steps = FAMILY_MOVES[family]
    for key, path, is_open in steps.records():
        item = STORED
        if row := known.targets.get(key):
            item = row.item.id
            keepers.add(row.keeper)
        elif not known.sources[key].stored:
            lost.append(key)
        records.append(PlannedRecord(key=key, path=str(path), digest=steps.digest(key, path), item=item, open=is_open))
    if lost:
        raise MoveFault(f"{len(lost)} open records have no item, first {lost[0]}.")
    if len(keepers) != 1:
        raise MoveFault(f"The items of the {family} are in {len(keepers)} Lists. The move needs one List.")
    return Plan(family, keepers.pop(), tuple(records))


def _old_questions() -> Iterable[tuple[str, Path, bool]]:
    docs = Path.home() / "rust/hanadocs"
    for path in sorted([*state_root().glob("*/questions/*.md"), *docs.glob("issues/question-*.md")]):
        record = update_registration.read_question_record(path)
        yield update_registration.staff_question_source_key(record), path, record.status == "open"


def _read_question(context: MoveContext) -> the_list.MovedQuestion:
    record = update_registration.read_question_record(Path(context.planned["path"]))
    return answer_sources.moved_question(record, context.item, context.destination, context.members,
                                         was_open=context.planned["open"])


def missing_history(item: list_records.ListItem, record: the_list.MovedQuestion) -> tuple[list_exchange.FiledExchange, ...]:
    """Give each exchange that the item does not hold with the same words, times and authors."""
    saved = {(entry.source_key, entry.exchange_id): entry for entry in item.filed_exchanges}
    return tuple(entry for entry in record.exchanges
                 if (held := saved.get((entry.source_key, entry.exchange_id))) is None or not _same_words(held, entry))


def _same_words(held: list_exchange.Exchange, source: list_exchange.Exchange) -> bool:
    if (held.question, held.asked_at, held.asker) != (source.question, source.asked_at, source.asker):
        return False
    if isinstance(source.answer, list_exchange.QuestionWithoutAnswer):
        # Keep a reply that only the item holds.
        return isinstance(held.answer, list_exchange.ExchangeAnswer) or held.answer is source.answer
    return isinstance(held.answer, list_exchange.ExchangeAnswer) and (
        (held.answerer, held.answer.text, held.answer.time) == (source.answerer, source.answer.text, source.answer.time))


def _compare_question(context: MoveContext, record: the_list.MovedQuestion) -> Comparison[the_list.MovedQuestion]:
    item = context.item
    missing = missing_history(item, record)
    registration = record.registration if not item.question_registration else None
    link: Path | NoRegistration = NoRegistration.UNREGISTERED
    if item.question_registration or record.registration:
        link = update_registration.question_link(update_registration.read_question_record(Path(context.planned["path"])))
    return Comparison(the_list.MovedQuestion(missing, registration) if missing or registration else HistoryComplete.MATCH, link)


def _join_questions(before: the_list.MovedQuestion, added: the_list.MovedQuestion) -> the_list.MovedQuestion:
    return the_list.MovedQuestion((*before.exchanges, *added.exchanges), added.registration or before.registration)


def _describe_question(record: the_list.MovedQuestion) -> str:
    return f"{len(record.exchanges)} exchanges{', registration' if record.registration else ''}"


def _change_question_source(planned: PlannedRecord) -> None:
    path = Path(planned["path"])
    _ = path.write_bytes(path.read_bytes() + b"\n")


def _change_question_history(keeper: staff.StaffId, identity: str) -> None:
    store = list_records.item_store(keeper)
    fields, body = store.read(identity)
    store.write(identity, {**fields, "filed_exchanges": "[]"}, body)


FAMILY_MOVES = {
    Family.QUESTIONS: FamilyMove(
        records=_old_questions, digest=_question_digest, read=_read_question, compare=_compare_question,
        join=_join_questions, save=the_list.save_moved_history, describe=_describe_question,
        change_source=_change_question_source, change_history=_change_question_history),
}


def missing_words(plan: Plan) -> dict[str, ItemWrite]:
    """Prepare one write for each item that lacks history."""
    return FAMILY_MOVES[plan.family].pending(plan)


def check(family: Family) -> list[CheckLine]:
    """Compare the live records with the saved plan. Change nothing."""
    plan = read_plan(family)
    known = obsolete_records.old_records()
    members = staff.snapshot()
    source_faults: list[str] = []
    destination_faults: list[str] = []
    history_faults: list[str] = []
    link_faults: list[str] = []
    registered = 0
    route_faults: list[str] = []
    for planned in plan.records:
        path = Path(planned["path"])
        if not path.is_file():
            source_faults.append(f"{planned['key']}: the old file is absent")
        elif FAMILY_MOVES[family].digest(planned["key"], path) != planned["digest"]:
            source_faults.append(f"{planned['key']}: the old file changed")
        target = known.targets.get(planned["key"])
        opened = target.item.id if target else STORED
        if opened != planned["item"]:
            route_faults.append(f"{planned['key']}: opens {opened or 'no item'}, not {planned['item'] or 'the stored record'}")
        if planned["item"] == STORED:
            continue
        row = known.rows.get(planned["item"])
        if row is None:
            destination_faults.append(f"{planned['key']}: {planned['item']} is absent")
            history_faults.append(f"{planned['key']}: {planned['item']} is absent")
        elif path.is_file():
            comparison = FAMILY_MOVES[family].inspect(plan, planned, row.item, members)
            if not comparison.complete:
                history_faults.append(f"{planned['key']}: {planned['item']} does not hold the same history")
            if isinstance(link := comparison.link, Path):
                registered += 1
                expected = f"{plan.keeper}/{planned['item']}.md"
                if not link.is_file() or link.read_bytes().strip() != expected.encode():
                    link_faults.append(f"{planned['key']}: {link} must name {expected}")
    route = list_settings.read_routes(list_records.folder(plan.keeper))[family]
    if route is not Route.MOVED:
        route_faults.append(f"the route of the {family} is: {route}")
    total, moved = len(plan.records), len(plan.moved())
    return [_line("source count", total, source_faults), _line("destination count", moved, destination_faults),
            _line("history check", moved, history_faults), _line("number link check", registered, link_faults),
            _line("route check", total, route_faults)]


def _line(name: str, expected: int, faults: list[str]) -> CheckLine:
    return CheckLine(name, max(0, expected - len(faults)), expected, tuple(faults))


def show_check(family: Family) -> bool:
    lines = check(family)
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


def move(family: Family) -> bool:
    """Move the family in one List stop. A fault gives back the old data and releases the List."""
    with list_stop.list_stop(f"move of the {family}") as stop:
        if list_settings.is_moved(family):
            raise MoveFault(f"The {family} moved before. Use check.")
        plan = make_plan(family)
        words = missing_words(plan)
        stop.back_up([plan_path(family)])
        stop.start_change()
        write_plan(plan)
        for identity, record in words.items():
            record.save()
            print(f"{identity}: {record.summary}")
        stop.start_check()
        list_settings.write_routes(list_records.folder(plan.keeper), {family: Route.MOVED})
        if not show_check(family):
            return False
        stop.switch()
    print("The List stays stopped. Release it: ~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/list_stop.py release")
    print("Or give back the old data: ~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/list_stop.py recover")
    return True


def show_plan(family: Family) -> None:
    plan = make_plan(family)
    items = Counter(planned["item"] for planned in plan.moved())
    print(f"{len(plan.records)} old records, {len(plan.moved())} with an item, {len(items)} items")
    for identity, record in missing_words(plan).items():
        print(f"{identity}: {record.summary}")


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("command", choices=("plan", "move", "check"))
    _ = parser.add_argument("family", choices=[str(family) for family in FAMILY_MOVES])
    options = parser.parse_args(arguments)
    family = Family(cast(str, options.family))
    try:
        match cast(str, options.command):
            case "plan":
                show_plan(family)
                return 0
            case "move":
                return 0 if move(family) else 1
            case _:
                return 0 if show_check(family) else 1
    except (OSError, ValueError, KeyError, update_registration.RegistrationFailure) as error:
        print(f"family_move: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
