"""Move one owner's reviewed work during a List stop."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from enum import Enum, auto
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.direct import plan_history, plan_sequence
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import user_zone
from scripts.list_stop import admission, list_stop
from scripts.production import item_refs, list_records, owner_mapping, owner_work, plan_document, queue_order, staff
from scripts.production import the_list, unit_queue, unit_queue_list, unit_queue_map
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem
from scripts.production.owner_mapping import (
    AddOnKeep, AddToPlan, Entry, FoundQuestion, MakePlan, NateApproval, NewItem, NewProposal, NotMoved, NotReviewed,
    OwnerMapping, RemovalQuestion, Result, Source, StyleTeamItem, UseItem,
)
from scripts.style import style_item, style_ledger

SOURCE = list_records.OWNER_MOVE_SOURCE
ENDED = (ItemState.CLOSED, ItemState.DELIVERED)


@dataclass(frozen=True)
class NeedsReview:
    entries: tuple[tuple[Entry, str], ...]


@dataclass(frozen=True)
class AlreadyMoved:
    report: Path


@dataclass(frozen=True)
class EntryReport:
    entry: Entry
    result: Result
    items: tuple[int, ...] = ()
    made: bool = False
    question: str = ""
    note: str = ""
    holder: int | None = None


class NoTarget(Enum):
    UNAVAILABLE = auto()


type QuestionTarget = str | int | NoTarget


@dataclass(frozen=True)
class MoveReport:
    owner: staff.StaffId
    entries: tuple[EntryReport, ...]
    differences: tuple[str, ...]
    documents: tuple[Path, ...]
    # The revision of the text that the move wrote to each document.
    written: dict[str, str]


def report_path(owner: staff.StaffId) -> Path:
    return owner_mapping.mapping_path(owner).with_name(f"{owner}-report.md")


def _document(entry: Entry) -> Path:
    return entry.path.with_name(entry.path.stem + "-list.md")


def _takes_lines(path: Path) -> bool:
    """Tell if the move can add lines to this document of a Plan."""
    if not path.is_file():
        return False
    text = path.read_text()
    sequence = plan_sequence.read(text)
    return not (sequence.unread_lines or plan_sequence.order_problems(sequence)
                or plan_history.owner_move_phases(text).open_sections)


def _answer(owner: staff.StaffRow, approval: NateApproval) -> str:
    """Keep the exact words of nate in one log line."""
    words = json.dumps(approval.words, ensure_ascii=False)
    said = list_records.short_list_time(approval.said, user_zone())
    return f"nate answered the check of the plan of {owner.name} on {said}: {words}"


_LABEL: dict[type[Result], str] = {
    NewItem: "new item", UseItem: "item that exists", MakePlan: "new Plan", NewProposal: "Proposal",
    FoundQuestion: "question to nate", RemovalQuestion: "question to nate", StyleTeamItem: "style item",
    AddToPlan: "addition to a Plan", NotMoved: "not moved", NotReviewed: "needs review",
}


def _differences(saved: OwnerMapping, current: OwnerMapping) -> tuple[str, ...]:
    previous = {row.entry.key: row.entry for row in saved.reviewed}
    changes = [f"Removed {entry.words} ({_LABEL[type(saved.results[key])]})." for key, entry in previous.items()
               if key not in current.results]
    reordered: dict[Path, str] = {}
    for row in current.reviewed:
        entry = row.entry
        key = entry.key
        label = _LABEL[type(current.results[key])]
        if key not in previous:
            changes.append(f"Added {entry.words} ({label}).")
        elif replace(previous[key], order=entry.order) != entry or saved.results[key] != current.results[key]:
            changes.append(f"Changed {entry.words} from {_LABEL[type(saved.results[key])]} to {label}.")
        elif previous[key].order != entry.order:
            reordered[entry.path] = f"The order of {entry.path} changed."
    return (*changes, *reordered.values())


def _title(words: str) -> str:
    limit = conf.read_or_repository("the_list", missing_keys_from_repository=True).whole("max_chars.title")
    if len(words) <= limit:
        return words
    title = words.partition(" - ")[0]
    return title if len(title) <= limit else words[:limit - 1].rstrip() + "…"


def _phase_body(section: str) -> str:
    heading, _, body = section.partition("\n")
    fields = re.compile(r"(?im)^[ \t]*(?:[-*] +)?\*\*(?:Status|Depends on|Owner|After):\*\*.*(?:\n|$)")

    def prose(text: str) -> str:
        text = fields.sub("", text)
        if heading.startswith(("## ", "##\t")):
            text = re.sub(r"(?m)^ {0,3}#{1,5}(?=[ \t]|$)", r"\g<0>#", text)
        return text

    parts: list[str] = []
    start = 0
    for fence in plan_history.MARKDOWN_FENCE_PATTERN.finditer(body):
        parts.extend((prose(body[start:fence.start()]), fence.group()))
        start = fence.end()
    return "".join((*parts, prose(body[start:]))).strip()


def _goal(body: str) -> str:
    prose = plan_history.MARKDOWN_FENCE_PATTERN.sub("\n", body)
    match = re.search(r"(?im)^[ \t]*(?:[-*] +)?\*\*Goal:\*\*[ \t]*", prose)
    if not match:
        return ""
    return re.split(r"\n[ \t]*(?:\n|(?:[-*] +)?\*\*[^*\n]+:\*\*)", prose[match.end():], maxsplit=1)[0].strip()


class Transfer:
    """Keep the destinations of one move until the queue map is saved."""

    def __init__(self, owner: staff.StaffRow, mapping: OwnerMapping) -> None:
        self.owner: staff.StaffRow = owner
        self.members: staff.StaffSnapshot = staff.local_snapshot()
        self.route: the_list.ReportRoute = the_list.report_route(owner.id, self.members)
        self.keeper: staff.StaffId = self.route.keeper
        self.entries: dict[str, Entry] = {row.entry.key: row.entry for row in mapping.reviewed}
        self.results: dict[str, Result] = dict(mapping.results)
        self.plans: dict[str, tuple[str, ...]] = {key: result.lines for key, result in self.results.items()
                                                  if isinstance(result, MakePlan)}
        self.lines: dict[str, str] = {line: key for key, lines in self.plans.items() for line in lines}
        self.extras: dict[str, list[str]] = {}
        self.numbers: dict[str, int] = {}
        self.targets: dict[str, str | int] = {}
        self.reports: dict[str, EntryReport] = {}
        for key, result in self.results.items():
            if isinstance(result, UseItem):
                self.numbers[key] = result.number
            elif isinstance(result, MakePlan) and result.container is not None:
                self.numbers[key] = result.container
            elif isinstance(result, AddToPlan):
                if result.place in self.plans[result.plan]:
                    self.extras.setdefault(result.place, []).append(key)
                else:
                    self.plans[result.plan] += (key,)
                    self.lines[key] = result.plan
        self.paths: dict[str, Path] = {key: _document(self.entries[key]) for key in self.plans}
        sources = {self.entries[key].path for key in self.plans}
        shared: dict[int, Path] = {}
        for key, result in self.results.items():
            if isinstance(result, MakePlan) and result.container is not None:
                saved = plan_document.document(self.item(result.container))
                if isinstance(saved, Path) and saved.resolve() not in sources:
                    self.paths[key] = saved.resolve()
                self.paths[key] = shared.setdefault(result.container, self.paths[key])
        self.documents: tuple[Path, ...] = tuple(dict.fromkeys(self.paths.values()))
        self.written: dict[str, str] = {}
        self.bodies: dict[str, str] = {}
        self.heads: dict[str, str] = {}
        self.unmarked: set[str] = {row.entry.key for row in mapping.reviewed if row.entry.source is Source.QUEUE
                         and isinstance(row.review, NotReviewed)}
        self.duplicates: dict[str, str] = {row.entry.key: row.review.same_as for row in mapping.reviewed
                           if isinstance(row.review, AddOnKeep) and row.review.same_as}

    def item(self, key: str | int) -> ListItem:
        number = key if isinstance(key, int) else self.numbers[key]
        return list_records.load(self.keeper, f"L{number}")

    def _question_target(self, result: FoundQuestion | RemovalQuestion) -> QuestionTarget:
        if result.ask_on is not None:
            path = list_records.item_store(self.keeper).path(f"L{result.ask_on}")
            if path.exists():
                item = self.item(result.ask_on)
                if item.state not in ENDED and not isinstance(item.owner, list_records.UnassignedOwner):
                    return result.ask_on
            return NoTarget.UNAVAILABLE
        if isinstance(result, RemovalQuestion):
            plan = next(iter(self.plans), NoTarget.UNAVAILABLE)
            if isinstance(plan, str) and plan in self.numbers and isinstance(self.item(plan).owner, list_records.UnassignedOwner):
                return NoTarget.UNAVAILABLE
            return plan
        queue = [key for key, entry in self.entries.items() if entry.source is Source.QUEUE
                 and isinstance(self.results[key], (NewItem, UseItem))]
        lines = (line for plan in self.plans.values() for line in plan)
        for key in (*lines, *queue):
            if key not in self.numbers:
                return key
            item = self.item(key)
            if item.owner == self.owner.id and item.state not in ENDED:
                return key
        return NoTarget.UNAVAILABLE

    def _befores(self, key: str) -> tuple[int | str, ...]:
        """Give the work before a line after the move. New work has only its entry key."""
        result = self.results[key]
        if not isinstance(result, (NewItem, UseItem)):
            return ()
        wait = (*result.wait.items, *(self.numbers.get(link, link) for link in result.wait.entries))
        if isinstance(result, NewItem):
            return wait
        item = self.item(key)
        saved = the_list.after_numbers(item)
        # The move adds no link to ended work, and no open link to a Working Task.
        fixed = item.state in ENDED or (item.state is ItemState.WORKING and list_records.item_type(item) is ItemType.TASK)
        return saved if fixed else (*saved, *wait)

    def _line_problems(self) -> Iterator[tuple[Entry, str]]:
        """Find each entry that its document cannot take as the next line."""
        for path in self.documents:
            lines = plan_sequence.read(path.read_text()).lines if _takes_lines(path) else ()
            present: set[int | str] = {line.number for line in lines if line.number is not None}
            waiting: dict[int | str, str] = {before: line.title for line in lines for before in line.after
                                             if isinstance(before, int)}
            for key in (key for plan, keys in self.plans.items() if self.paths[plan] == path for key in keys):
                entry = self.entries[key]
                place = self.numbers.get(key, key)
                if place in present:
                    yield entry, f"L{place} is already a line of {path}. Choose another item or drop this entry."
                elif place in waiting:
                    yield entry, (f'The line "{waiting[place]}" waits for this work but comes before it in {path}. '
                                  + "Remove that wait or correct the order.")
                present.add(place)
                waiting.update(dict.fromkeys(self._befores(key), entry.words))

    def review(self) -> NeedsReview | None:
        missing: list[tuple[Entry, str]] = []
        new: set[Path] = set()
        for key, result in self.results.items():
            entry = self.entries[key]
            if isinstance(result, MakePlan):
                if result.container is not None and self.item(result.container).state in ENDED:
                    missing.append((entry, "Choose an open item for this plan."))
                path = self.paths[key]
                if path != _document(entry):
                    if path not in new and not _takes_lines(path):
                        missing.append((entry, f"Correct the document of L{result.container}. {path} cannot take more lines."))
                    continue
                new.add(path)
                if path.exists() or path.is_symlink():
                    missing.append((entry, f"Choose another plan path. {path} already exists."))
            if key in self.unmarked or isinstance(result, NotReviewed):
                missing.append((entry, "Review this entry."))
            if isinstance(result, (FoundQuestion, RemovalQuestion)):
                if isinstance(result, FoundQuestion):
                    code, _, reason = result.recommend.partition(":")
                    if code.strip() not in list_records.FoundWorkAnswer or not reason.strip():
                        missing.append((entry, "Give a recommendation and its reason."))
                    if not result.done_when.strip():
                        missing.append((entry, "Give the done when text."))
                target = self._question_target(result)
                if isinstance(target, NoTarget):
                    missing.append((entry, "Choose an item for this question."))
                else:
                    self.targets[key] = target
        missing.extend(self._line_problems())
        return NeedsReview(tuple(missing)) if missing else None

    def _prepare(self) -> None:
        new = [key for key, result in self.results.items() if key not in self.numbers and
               (isinstance(result, (NewItem, NewProposal, MakePlan)) or key in self.lines)]
        for key, reserved in zip(new, the_list.reserve_numbers(self.keeper, len(new)), strict=True):
            self.numbers[key] = reserved.number
        for plan, lines in self.plans.items():
            path = self.entries[plan].path
            text = path.read_text()
            sections = plan_history.owner_move_phases(text).open_sections
            fences = [range(m.start(), m.end()) for m in plan_history.MARKDOWN_FENCE_PATTERN.finditer(text)]
            first = next((m.start() for m in plan_history.PHASE_HEADING_PATTERN.finditer(text)
                          if not any(m.start() in fence for fence in fences)), len(text))
            self.heads[plan] = text[:first].rstrip()
            for line in lines:
                entry = self.entries[line]
                self.bodies[line] = _phase_body(sections[entry.phase]) if entry.phase else entry.words
            for line in lines:
                for extra in self.extras.get(line, ()):
                    self.numbers[extra] = self.numbers[line]

    def _wait(self, key: str) -> unit_queue_list.AfterWork:
        result = self.results[key]
        if not isinstance(result, (NewItem, UseItem)):
            return unit_queue_list.AfterWork()
        wait = result.wait
        numbers = (*wait.items, *(self.numbers[link] for link in wait.entries))
        return unit_queue_list.AfterWork(tuple(dict.fromkeys(numbers)), wait.words)

    def _extra(self, key: str) -> str:
        return "\n\n".join(self.entries[extra].words for extra in self.extras.get(key, ()))

    def _new(self, key: str) -> None:
        entry, result = self.entries[key], self.results[key]
        state = result.state if isinstance(result, NewItem) else ItemState.QUEUED
        changes: the_list.ItemChanges = {}
        if state is ItemState.WORKING:
            changes["eta"] = list_records.EtaStatus.NO_ETA_YET
        if key in self.lines:
            changes["part_of"] = self.numbers[self.lines[key]]
            description = _goal(self.bodies[key]) if entry.phase else entry.words
            changes["description"] = "\n\n".join(filter(None, (description, self._extra(key))))
        if isinstance(result, NewItem) and result.approval:
            changes.update(marks=frozenset({ItemMark.NEEDS_ME}), needs_me_sentence=result.approval)
        item = unit_queue_list.make_item(self.owner, self.route, entry.words, self.numbers[key], self._wait(key),
                                         state, approved=entry.source is not Source.QUEUE,
                                         source=SOURCE, changes=changes)
        self.reports[key] = EntryReport(entry, result, (item.number,), made=True)

    def _existing(self, key: str) -> None:
        entry, result = self.entries[key], self.results[key]
        assert isinstance(result, UseItem)
        item = self.item(key)
        report = EntryReport(entry, result, (item.number,))
        if item.state in ENDED:
            self.reports[key] = replace(report, note=f"{item.id} is {item.state.value}. It did not change.")
            return
        wait = self._wait(key)
        if item.state is ItemState.WORKING and list_records.item_type(item) is ItemType.TASK:
            open_links = [number for number in wait.items if not the_list.before_done(self.item(number))]
            words = [f"After item {number}" for number in open_links]
            wait = unit_queue_list.AfterWork(tuple(n for n in wait.items if n not in open_links),
                                             "\n".join(filter(None, (wait.words, *words))))
        if wait.items or wait.words:
            item = the_list.wait_after(self.keeper, item.id, wait.items, wait.words, source=SOURCE)
        changes: the_list.ItemChanges = {}
        if result.approval:
            changes.update(marks=item.marks | {ItemMark.NEEDS_ME}, needs_me_sentence=result.approval)
        if extra := self._extra(key):
            changes["description"] = "\n\n".join(filter(None, (item.description, extra)))
        if changes:
            item = the_list.update(self.keeper, item.id, changes, source=SOURCE)
        if result.proof:
            if item.state is ItemState.WORKING:
                event = list_records.StepStarted(f"owner-move-{key}", item.working_count, "owner_transfer",
                                                 self.owner.name, list_records.WorkStep.PROVING, the_list.now())
                _ = the_list.record_step(self.keeper, item.id, event, source=SOURCE)
            else:
                report = replace(report, note=f"{item.id} needs proof but is {item.state.value}.")
        self.reports[key] = report

    def _proposal(self, key: str) -> None:
        entry = self.entries[key]
        title = _title(entry.words)
        item = the_list.add(self.keeper, title, owner=self.owner.id, source=SOURCE,
            number=the_list.ReservedNumber(self.numbers[key]), requested_by=self.owner.id,
            changes={"state": ItemState.NEW, "item_type": ItemType.PROPOSAL, "producer": self.route.producer,
                     "unit": self.route.unit, "description": entry.words if title != entry.words else ""})
        self.reports[key] = EntryReport(entry, self.results[key], (item.number,), made=True)

    def _plan(self, key: str) -> None:
        entry, result = self.entries[key], self.results[key]
        assert isinstance(result, MakePlan)
        lines = [self.item(line) for line in self.plans[key]]
        report = EntryReport(entry, result, (self.numbers[key],), made=result.container is None)
        if result.container is None:
            plan = the_list.add(self.keeper, _title(entry.words), owner=self.route.producer, source=SOURCE,
                number=the_list.ReservedNumber(self.numbers[key]), requested_by=self.owner.id,
                changes={"item_type": ItemType.PLAN, "producer": self.route.producer, "unit": self.route.unit,
                         "state": ItemState.QUEUED})
        else:
            plan = self.item(key)
            if list_records.item_type(plan) is not ItemType.PLAN:
                active = tuple(line.number for line in lines if line.state not in ENDED)
                plan = the_list.make_plan(self.keeper, plan.id, active, f"owner-move-{key}", made_by=SOURCE)
                if plan.state is not ItemState.QUEUED:
                    plan = the_list.update(self.keeper, plan.id, {"state": ItemState.QUEUED}, source=SOURCE)
            elif plan.state is ItemState.NEW:
                plan = the_list.update(self.keeper, plan.id, {"state": ItemState.QUEUED}, source=SOURCE)
        for line in self.plans[key]:
            item = self.item(line)
            if item.state not in ENDED and item.part_of != plan.number:
                _ = the_list.update(self.keeper, item.id, {"part_of": plan.number}, source=SOURCE)
        revision = self._document(key, plan)
        answer = (_answer(self.owner, result.approved) if result.approved is not None
                  else the_list.NotRecorded.NO_ANSWER)
        _ = the_list.record_plan_move(self.keeper, plan.id, revision, answer, source=SOURCE)
        self.reports[key] = report

    def _document(self, key: str, plan: ListItem) -> str | the_list.NotRecorded:
        """Write the lines. Return the new revision if no earlier text waits for a press of nate."""
        path = self.paths[key]
        earlier = plan_sequence.read(path.read_text()) if path.exists() else None
        parts = [self.heads[key]]
        if earlier is not None:
            if not re.match(r" {0,3}#{1,3}[ \t]", self.heads[key]):
                parts.insert(0, f"# {self.entries[key].words}")
            parts.insert(0, earlier.text.rstrip())
        for line in self.plans[key]:
            item = self.item(line)
            owner = self.members.page_name(item.owner, str(item.owner))
            after = ", ".join(f"item {n}" for n in the_list.after_numbers(item)) or "none"
            parts.append(f"### Item {item.number} — {item.title}\n**Owner:** {owner}\n**After:** {after}")
            parts.extend((self.bodies[line], self._extra(line)))
        text = "\n\n".join(filter(None, parts)) + "\n"
        sequence = plan_sequence.read(text)
        numbers = (*(earlier.numbers if earlier else ()), *(self.numbers[line] for line in self.plans[key]))
        problems = plan_sequence.order_problems(sequence)
        if sequence.numbers != numbers or sequence.unread_lines or problems:
            raise ValueError(f"Check the lines of {path}. Expected {numbers}. {sequence.unread_lines} {problems}")
        if earlier is not None:
            atomic_file.write_text_atomic(path, text)
            waits = plan_document.awaits_press(plan, earlier.revision)
        else:
            replaced = plan_document.document(plan)
            # A Plan without a settled revision never had a press to wait for.
            waits = (isinstance(replaced, Path) and bool(plan_document.settled_revisions(plan))
                     and plan_document.awaits_press(plan, plan_sequence.read(replaced.read_text()).revision))
            if not atomic_file.create_text_atomic(path, text):
                raise FileExistsError(path)
            _ = plan_document.save_document(self.keeper, plan.id, path, "")
        self.written[str(path)] = sequence.revision
        return the_list.NotRecorded.STILL_WAITS if waits else sequence.revision

    def _question(self, key: str) -> None:
        entry, result = self.entries[key], self.results[key]
        item = self.item(self.targets[key])
        caller = self.owner if self.owner.id in (item.owner, item.producer) else self.members.by_id(item.producer)
        assert caller is not None
        request = f"owner-move-{key}"
        if isinstance(result, FoundQuestion):
            code, _, reason = result.recommend.partition(":")
            subject = list_records.FoundWork(_title(entry.words), entry.words, result.done_when, ItemType.ENHANCEMENT,
                                             list_records.FoundWorkAnswer(code.strip()), reason.strip())
            question = the_list.found_work(self.keeper, item.id, caller, subject, request=request)
        else:
            words = f"{entry.words}\nShould we remove this work or keep it?"
            question = the_list.ask_question(self.keeper, item.id, caller, words, waits=False, request=request)
        self.reports[key] = EntryReport(entry, result, (item.number,), question=question.question_id)

    def _style(self, key: str) -> None:
        result = self.results[key]
        assert isinstance(result, StyleTeamItem)
        previous = next((row for row in self.reports.values() if isinstance(row.result, StyleTeamItem)), None)
        if previous:
            self.reports[key] = EntryReport(self.entries[key], result, previous.items)
        else:
            worktree = self.owner.worktree
            database = (style_ledger.ledger_location(worktree.path).database
                        if isinstance(worktree, staff.PresentWorktree) else None)
            item = style_item.publish_in_stop(self.owner.id, database)
            self.reports[key] = EntryReport(self.entries[key], result, (item.number,), made=result.number is None)

    def _addition(self, key: str) -> None:
        if key in self.lines:
            self._new(key)
        else:
            self.reports[key] = EntryReport(self.entries[key], self.results[key], (self.numbers[key],))

    def _drop(self, key: str) -> None:
        ref = self.duplicates.get(key, "")
        holder = int(ref[1:]) if item_refs.LIST_ITEM.fullmatch(ref) else self.numbers.get(ref)
        note = f"L{holder} holds the same work." if holder else ""
        self.reports[key] = EntryReport(self.entries[key], self.results[key], holder=holder, note=note)

    def _order(self) -> None:
        keys = [line for lines in self.plans.values() for line in lines]
        keys.extend(key for key in self.entries if key not in self.lines)
        places: dict[staff.StaffId, list[str]] = {}
        for key in keys:
            if self.reports[key].made:
                item = self.item(self.reports[key].items[0])
                if item.state is ItemState.QUEUED and not isinstance(item.owner, list_records.UnassignedOwner):
                    places.setdefault(item.owner, []).append(item.id)
        for owner, additions in places.items():
            with queue_order.locked(owner):
                existing = tuple(row.item.id for row in owner_work.read(owner)
                                 if isinstance(row.place, int) and row.item.id not in additions)
                queue_order.write(owner, (*existing, *additions))

    def _queue_rows(self) -> tuple[unit_queue_map.QueueRow, ...]:
        rows: list[unit_queue_map.QueueRow] = []
        for key, entry in self.entries.items():
            if entry.source is Source.QUEUE:
                report = self.reports[key]
                kind = unit_queue_map.MadeItem if report.made else unit_queue_map.NamedItem
                target = kind(report.items[0]) if report.items else unit_queue_map.NotMoved.DROPPED
                rows.append(unit_queue_map.QueueRow(entry.order, entry.words, entry.after, target))
        return tuple(rows)

    def write(self) -> None:
        self._prepare()
        writers: dict[type[Result], Callable[[str], None]] = {
            NewItem: self._new, UseItem: self._existing, AddToPlan: self._addition, MakePlan: self._plan,
            NewProposal: self._proposal, FoundQuestion: self._question, RemovalQuestion: self._question,
            StyleTeamItem: self._style, NotMoved: self._drop,
        }
        # Create the lines before entries that wait for them. A question needs its item.
        order = dict.fromkeys((*self.lines, *self.entries))
        for key in (*[k for k in order if k not in self.plans and k not in self.targets], *self.plans, *self.targets):
            writers[type(self.results[key])](key)
        self._order()
        unit_queue_map.save(self.owner.id, self._queue_rows())

    def check(self) -> None:
        if self.reports.keys() != self.entries.keys():
            raise ValueError("The report does not cover each entry.")
        made: set[int] = set()
        for row in self.reports.values():
            for number in row.items:
                _ = self.item(number)
                if row.made:
                    if number in made:
                        raise ValueError(f"Two entries made L{number}.")
                    made.add(number)
        if unit_queue_map.read(self.owner.id) != self._queue_rows():
            raise ValueError("The queue map does not match the queue.")
        _ = owner_work.queue_output(self.owner.id, self.members, False)


def _publish(report: MoveReport) -> None:
    path = report_path(report.owner)
    lines = [f"# Owner move for {report.owner}", "", "## New items"]
    lines.extend(f"- L{row.items[0]} {row.entry.words}" for row in report.entries if row.made)
    no_status = [row for row in report.entries if row.entry.no_status]
    if no_status:
        lines.extend(("", "## Phases with no status", "",
                      "The plan gives no status for these phases. The move read them as open.", ""))
        for row in no_status:
            item = f"L{row.items[0]} " if row.items else ""
            lines.append(f"- {item}{row.entry.words}")
    lines.extend(("", "## Dropped entries"))
    lines.extend(f"- {row.entry.words} — {row.result.reason}" for row in report.entries if isinstance(row.result, NotMoved))
    lines.extend(("", "## Differences"))
    lines.extend(f"- {difference}" for difference in report.differences)
    lines.extend(("", "## Entries"))
    for row in report.entries:
        items = " ".join(f"L{number}" for number in row.items)
        lines.append(" ".join(filter(None, ("-", row.entry.key, row.entry.words, _LABEL[type(row.result)],
                                             items, row.question, row.note))))
    text = "\n".join(lines) + "\n"
    data = json.dumps(asdict(report), default=str, ensure_ascii=False, indent=2)
    atomic_file.write_text_atomic(path.with_suffix(".json"), data + "\n")
    atomic_file.write_text_atomic(path, text)
    print(text, end="", flush=True)


def run(owner: staff.StaffRow) -> MoveReport | NeedsReview | AlreadyMoved:
    lock = unit_queue.state_path(owner.id).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(lock):
        if unit_queue_map.moved(owner.id):
            return AlreadyMoved(report_path(owner.id))
        with list_stop.list_stop(f"owner-move-{owner.id}") as stop:
            saved = owner_mapping.load(owner.id)
            current = owner_mapping.current(owner)
            move = Transfer(owner, current)
            if missing := move.review():
                return missing
            stop.back_up(move.documents)
            stop.start_change()
            move.write()
            stop.start_check()
            move.check()
            report = MoveReport(owner.id, tuple(move.reports[key] for key in move.entries),
                                _differences(saved, current), move.documents, move.written)
            _publish(report)
            stop.switch()
            return report


class Destination(TypedDict):
    entry: dict[str, str]
    items: list[int]
    question: str
    holder: int | None


class ReportData(TypedDict):
    entries: list[Destination]
    written: NotRequired[dict[str, str]]


def _report_data(owner: staff.StaffId) -> ReportData:
    return cast(ReportData, json.loads(report_path(owner).with_suffix(".json").read_text()))


def _keep_edits(owner: staff.StaffId, stop: list_stop.ListStop) -> None:
    """Copy each document that differs from the text of the move, because the restore replaces it."""
    # Only a switched move has its own report. Without it, copy each document.
    switched = stop.record.state is admission.StopState.SWITCHED
    written = _report_data(owner).get("written", {}) if switched else {}
    for path in stop.files_to_restore():
        if not path.is_file():
            continue
        data = path.read_bytes()
        revision = hashlib.sha256(data).hexdigest()
        if revision != written.get(str(path)):
            # The revision in the name keeps the copy of an earlier restore that did not end.
            copy = report_path(owner).with_name(f"{owner}-{path.stem}-{revision[:12]}{path.suffix}")
            atomic_file.write_bytes_atomic(copy, data)
            print(f"The present text of {path} is in {copy}.", flush=True)


@admission.admitted
def answer(owner: staff.StaffRow, key: str, text: str) -> str:
    number: int | None = None
    question = ""
    if unit_queue_map.moved(owner.id):
        data = _report_data(owner.id)
        entry = next((row for row in data["entries"] if row["entry"]["key"] == key), None)
        if entry is None:
            raise ValueError(f"The report has no entry {key}.")
        number = entry["items"][0] if entry["items"] else entry.get("holder")
        question = entry["question"]
    elif key not in owner_mapping.load(owner.id).results:
        raise ValueError(f"The mapping has no entry {key}.")
    members = staff.local_snapshot()
    author = members.by_current_session(staff.caller_identity())
    name = author.name if author else staff.caller_identity() or "showrunner"
    path = owner_mapping.mapping_path(owner.id).with_name(f"{owner.id}-answers.json")
    with file_lock.exclusive(path.with_suffix(".lock")):
        rows = cast(list[dict[str, str]], json.loads(path.read_text())) if path.exists() else []
        record = {"key": key, "author": name, "text": text}
        if record not in rows:
            rows.append(record)
            atomic_file.write_text_atomic(path, json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        if number is None:
            return str(path)
        keeper = the_list.report_route(owner.id, members).keeper
        store = list_records.item_store(keeper)
        with store.locked():
            item = list_records.load(keeper, f"L{number}")
            status = next((q.status for q in item.agent_questions
                           if q.question_id == question and q.request == f"owner-move-{key}"), None)
            if isinstance(status, list_records.AgentQuestionAnswer) and isinstance(status.number, int):
                item = list_records.load(keeper, f"L{status.number}")
            target = question if isinstance(status, list_records.AgentQuestionOpen) else key
            words = f"Answer from {name} for {target}: {' '.join(text.splitlines())}"
            if not any(change.what == words for change in item.log):
                moment = the_list.now()
                note = list_records.ItemChange(moment, words, SOURCE)
                the_list.save_item(store, replace(item, updated=moment, log=(*item.log, note)))
            return f"{item.id} {target}"


class Arguments(argparse.Namespace):
    command: str = ""
    owner: str = ""
    entry: str = ""
    text: str = ""


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    late = commands.add_parser("answer")
    for command in (late, commands.add_parser("run"), commands.add_parser("release"), commands.add_parser("restore")):
        _ = command.add_argument("owner")
    _ = late.add_argument("entry")
    _ = late.add_argument("--text", required=True)
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        members = staff.local_snapshot()
        row = members.resolve_member_reference(args.owner)
        owner = row if isinstance(row, staff.StaffRow) else members.by_path(args.owner)
        if owner is None:
            raise ValueError(f"Unknown owner {args.owner}.")
        if args.command == "run":
            result = run(owner)
            if isinstance(result, NeedsReview):
                for entry, reason in result.entries:
                    print(entry.key, entry.words, reason)
                return 1
            if isinstance(result, AlreadyMoved):
                if admission.is_stopped():
                    print("The List is stopped. Run release or restore.")
                else:
                    print(f"The owner already uses the List. See {result.report}.")
        elif args.command == "answer":
            print(answer(owner, args.entry, args.text))
        else:
            with list_stop.saved_stop() as stop:
                if stop.record.name != f"owner-move-{owner.id}":
                    raise ValueError(f"The stop {stop.record.name} does not belong to {owner.name}.")
                if args.command == "release":
                    stop.release()
                else:
                    _keep_edits(owner.id, stop)
                    stop.recover()
        return 0
    except (OSError, ValueError, list_records.ListError) as error:
        print(f"owner_transfer: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
