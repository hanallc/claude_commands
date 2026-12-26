"""Review the old work of one owner without changing its sources or the List."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import cast

from scripts.direct import pass_record, plan_history
from scripts.lib import atomic_file, file_lock, unit_runs
from scripts.production import item_refs, list_records, owner_report, staff, the_list, unit_queue, unit_queue_list
from scripts.production.list_records import ItemState
from scripts.style import style_item


class Source(StrEnum):
    QUEUE = "queue"
    PLAN = "plan"
    PHASE = "phase"
    NEXT = "next"
    ADD_ON = "add-on"


@dataclass(frozen=True)
class Entry:
    key: str
    source: Source
    path: Path
    order: int
    words: str
    after: str = ""
    phase: str = ""
    plan: str = ""
    done: bool = False
    no_status: bool = False


class NotReviewed(Enum):
    NOT_REVIEWED = "not reviewed"


@dataclass(frozen=True)
class Drop:
    reason: str


@dataclass(frozen=True)
class NateApproval:
    """The exact words of nate that approve a plan, and the time of the words."""
    words: str
    said: datetime


@dataclass(frozen=True)
class Keep:
    item: int | None = None
    proof: bool = False
    approval: str = ""
    working: bool = False
    approved: NateApproval | None = None


class Action(StrEnum):
    ADD = "add"
    REMOVE = "remove"


class Answer(StrEnum):
    NONE = "none"
    NEXT = "next"
    CURRENT = "current"
    REMOVE = "remove"
    KEEP = "keep"


@dataclass(frozen=True)
class AddOnKeep:
    action: Action = Action.ADD
    answer: Answer = Answer.NONE
    target: str = ""
    same_as: str = ""
    finished: bool = False
    ask_on: int | None = None
    recommend: str = ""
    done_when: str = ""


type Review = NotReviewed | Drop | Keep | AddOnKeep


@dataclass(frozen=True)
class Reviewed:
    entry: Entry
    review: Review


@dataclass(frozen=True)
class Wait:
    items: tuple[int, ...] = ()
    entries: tuple[str, ...] = ()
    words: str = ""


@dataclass(frozen=True)
class ListFacts:
    """What classify needs from outside the entries."""
    named: Mapping[str, int]
    waits: Mapping[str, Wait]
    style_plans: frozenset[str] = field(default_factory=frozenset[str])
    style_item: int | None = None


@dataclass(frozen=True)
class NotMoved:
    reason: str


@dataclass(frozen=True)
class UseItem:
    number: int
    wait: Wait
    proof: bool
    approval: str


@dataclass(frozen=True)
class NewItem:
    state: ItemState
    wait: Wait
    approval: str


@dataclass(frozen=True)
class NewProposal:
    pass


@dataclass(frozen=True)
class MakePlan:
    container: int | None
    lines: tuple[str, ...]
    approved: NateApproval | None = None


@dataclass(frozen=True)
class AddToPlan:
    plan: str
    place: str


@dataclass(frozen=True)
class FoundQuestion:
    ask_on: int | None
    recommend: str
    done_when: str


@dataclass(frozen=True)
class RemovalQuestion:
    ask_on: int | None


@dataclass(frozen=True)
class StyleTeamItem:
    number: int | None


type Result = (NotReviewed | NotMoved | UseItem | NewItem | NewProposal | MakePlan | AddToPlan
               | FoundQuestion | RemovalQuestion | StyleTeamItem)


@dataclass(frozen=True)
class OwnerMapping:
    owner: staff.StaffId
    reviewed: tuple[Reviewed, ...]
    results: Mapping[str, Result]
    absent: tuple[Path, ...]
    unit_rows: tuple[owner_report.OwnerReportEntry, ...]
    plans: tuple[Path, ...] = ()
    add_ons: tuple[Path, ...] = ()
    facts: ListFacts = field(default_factory=lambda: ListFacts({}, {}))


@dataclass(frozen=True)
class Sources:
    entries: tuple[Entry, ...]
    absent: tuple[Path, ...]
    plans: tuple[Path, ...]
    add_ons: tuple[Path, ...]
    style_plans: frozenset[str]
    done: frozenset[tuple[Path, str]]


def _add_on(facts: AddOnKeep, plans: list[str], phases: Mapping[str, str],
            numbers: Mapping[str, int]) -> Result:
    if facts.action is Action.REMOVE:
        if facts.answer is Answer.KEEP:
            return NotMoved("The answer is keep.")
        if facts.finished:
            return NotMoved("The owner already removed it.")
        number = int(facts.target[1:]) if item_refs.LIST_ITEM.fullmatch(facts.target) else None
        if facts.answer is Answer.REMOVE:
            if number is not None:
                return RemovalQuestion(number)
            return NotMoved(f"The removal applies to {facts.target}.")
        return RemovalQuestion(facts.ask_on or number)
    if facts.answer is Answer.NEXT:
        return NewProposal()
    if facts.answer is Answer.CURRENT:
        if facts.finished:
            return NotMoved("The work is done.")
        target = facts.target
        if item_refs.LIST_ITEM.fullmatch(target):
            number = int(target[1:])
            target = next((key for key in phases if numbers.get(key) == number), "")
            if not target:
                return NotReviewed.NOT_REVIEWED
        if target in phases:
            return AddToPlan(phases[target], target)
        if target.startswith(("plan-", "phase-")) and target not in plans:
            return NotReviewed.NOT_REVIEWED
        if not plans:
            return NewItem(ItemState.QUEUED, Wait(), "")
        return AddToPlan(target if target in plans else plans[0], target)
    if facts.same_as:
        return NotMoved(f"{facts.same_as} holds the same work.")
    return FoundQuestion(facts.ask_on, facts.recommend, facts.done_when)


def classify(reviewed: tuple[Reviewed, ...], facts: ListFacts) -> dict[str, Result]:
    """Apply the owner review before the rules for each source."""
    results: dict[str, Result] = {}
    keys = {row.entry.key for row in reviewed}
    numbers = dict(facts.named)
    for row in reviewed:
        review = row.review
        if isinstance(review, Keep) and review.item is not None:
            numbers[row.entry.key] = review.item
        if isinstance(review, AddOnKeep) and any(
                re.fullmatch(r"(?:queue|plan|phase|next|add-on)-[0-9a-f]{8}", ref) and ref not in keys
                for ref in (review.target, review.same_as)):
            results[row.entry.key] = NotReviewed.NOT_REVIEWED
    removals = {review.target: row.entry.words for row in reviewed
                if row.entry.key not in results and isinstance(review := row.review, AddOnKeep) and review.action is Action.REMOVE
                and review.answer is Answer.REMOVE and not review.finished}
    plans: list[str] = []
    phases: dict[str, str] = {}
    for row in reviewed:
        entry, review = row.entry, row.review
        key, source = entry.key, entry.source
        if isinstance(review, Drop):
            results[key] = NotMoved(review.reason)
        elif source is not Source.ADD_ON and key in removals:
            results[key] = NotMoved(removals[key])
        elif key in facts.style_plans:
            results[key] = StyleTeamItem(facts.style_item)
        elif entry.plan in facts.style_plans:
            results[key] = NotMoved("The style list holds this ticket.")
        elif source is Source.NEXT and entry.done:
            results[key] = NotMoved("Done in the old file.")
        elif source is Source.PHASE:
            phases[key] = entry.plan
        elif isinstance(review, NotReviewed):
            results[key] = review
        elif source is Source.PLAN:
            plans.append(key)
        elif source is Source.NEXT:
            results[key] = NewProposal()

    for key, plan in phases.items():
        if plan not in plans:
            results[key] = results.get(plan, NotReviewed.NOT_REVIEWED)
    phases = {key: plan for key, plan in phases.items() if plan in plans}
    for row in reviewed:
        entry, review = row.entry, row.review
        key = entry.key
        if key in results:
            continue
        if entry.source is Source.ADD_ON:
            results[key] = _add_on(review if isinstance(review, AddOnKeep) else AddOnKeep(),
                                   plans, phases, numbers)
            continue
        keep = review if isinstance(review, Keep) else Keep()
        if entry.source is Source.PLAN:
            lines = tuple(line for line, plan in phases.items() if plan == key)
            results[key] = MakePlan(keep.item, lines, keep.approved)
            continue
        wait = facts.waits.get(key, Wait())
        if wait.entries:
            links = tuple(link for link in wait.entries if link in phases)
            if entry.source is Source.PHASE:
                wait = replace(wait, entries=links)
            elif links:
                wait = Wait(entries=links[:1])
            else:
                item = next((numbers[link] for link in wait.entries if link in numbers), None)
                wait = Wait(items=(item,)) if item else Wait(words=f"After {entry.after}")
        number = numbers.get(key)
        if number is not None:
            results[key] = UseItem(number, wait, keep.proof, keep.approval)
        else:
            working = entry.source is Source.PHASE and keep.working
            results[key] = NewItem(ItemState.WORKING if working else ItemState.QUEUED, wait, keep.approval)
    return {row.entry.key: results[row.entry.key] for row in reviewed}


def _bullets(text: str) -> Iterator[tuple[bool, str]]:
    """Keep indented lines with the bullet across blank lines."""
    paragraph: list[str] = []
    bullet = False
    for line in text.splitlines():
        starts = line.startswith(("- ", "* ", "+ "))
        if paragraph and (starts or (not line.strip() and not bullet) or
                          (bullet and line.strip() and not line[0].isspace())):
            yield bullet, " ".join(paragraph)
            paragraph.clear()
            bullet = False
        if starts:
            bullet = True
            line = line[2:]
        if line.strip():
            paragraph.append(line.strip())
    if paragraph:
        yield bullet, " ".join(paragraph)


def _sections(text: str) -> Iterator[tuple[str, str]]:
    plain = plan_history.MARKDOWN_FENCE_PATTERN.sub("", text)
    parts = re.split(r"(?m)^#{2,}[ \t]+(.+)$", re.sub(r"(?m)^# .*$", "", plain))
    yield "", parts[0]
    for index in range(1, len(parts), 2):
        yield parts[index].strip(), parts[index + 1]


def _add_on_words(text: str) -> Iterator[str]:
    for title, section in _sections(text):
        heading = "" if not title or title.casefold() == "items to consider" else f"{title}: "
        for _, words in _bullets(section):
            yield heading + words


def _next_words(text: str) -> Iterator[tuple[str, bool]]:
    for title, section in _sections(text):
        bullets = [words for bullet, words in _bullets(section) if bullet]
        if title and bullets and re.match(r"\*\*[^*]+:\*\*", bullets[0]):
            yield f"{title}: {' '.join(section.split())}", False
            continue
        for words in bullets:
            check = re.match(r"^\[([ xX])\]\s*", words)
            if check:
                words = words[check.end():]
            yield re.sub(r"^\*\*(.+?)\*\*", r"\1", words), bool(check and check[1] != " ")


def _started(run: tuple[Path, dict[str, object]]) -> float:
    for key in ("run_started_at", "timestamp_epoch"):
        value = run[1].get(key)
        if isinstance(value, int | float):
            return value
    return 0


def _run_plans(owner: staff.StaffRow) -> Iterator[Path]:
    members = staff.local_snapshot()
    for _, event in sorted(plan_history.run_starts(), key=_started, reverse=True):
        member = unit_runs.recorded_run_owner(event, members)
        if not isinstance(member, staff.StaffRow) or member.id != owner.id:
            continue
        fields = dict(event)
        if not isinstance(owner.worktree, staff.WorktreeUnfilled):
            pass_record.staff_paths(fields, owner)
        folder, doc = fields.get("working_dir"), fields.get("plan_doc")
        if isinstance(folder, str) and folder and isinstance(doc, str) and doc:
            yield plan_history.resolve_plan_path(Path(folder), doc)


def read_sources(owner: staff.StaffRow, *, plans: tuple[Path, ...] = (), add_ons: tuple[Path, ...] = ()) -> Sources:
    """Read each file once. Count equal entries within their source file."""
    entries: list[Entry] = []
    absent: list[Path] = []
    occurrences: Counter[str] = Counter()

    def add(source: Source, path: Path, order: int, words: str, after: str = "", *,
            phase: str = "", plan: str = "", done: bool = False, no_status: bool = False) -> str:
        identity = json.dumps([source, str(path), phase, words, after, done])
        occurrences[identity] += 1
        digest = hashlib.sha256(f"{identity}/{occurrences[identity]}".encode()).hexdigest()
        key = f"{source}-{digest[:8]}"
        entries.append(Entry(key, source, path, order, words, after, phase, plan, done, no_status))
        return key

    queue = unit_queue.state_path(owner.id)
    if not queue.exists():
        absent.append(queue)
    for order, item in enumerate(unit_queue.read_items(owner.id), 1):
        _ = add(Source.QUEUE, queue, order, item.text, item.after)

    docs = [owner.doc.path] if isinstance(owner.doc, staff.LiveDoc) else []
    docs.extend(_run_plans(owner))
    docs.extend(plans)
    if isinstance(owner.worktree, staff.PresentWorktree):
        folder = owner.worktree.path / "docs/style-production/units"
        docs.extend(path for path in sorted(folder.glob("*.md")) if path.is_file() and _standing(path.read_text()))
    plans = tuple(dict.fromkeys(doc.expanduser().resolve() for doc in docs if not doc.expanduser().is_dir()))
    style_plans: set[str] = set()
    done_ids: set[tuple[Path, str]] = set()
    siblings: set[Path] = set()
    for path in plans:
        if not path.exists():
            absent.append(path)
            continue
        text = path.read_text()
        phases, open_sections, no_status = plan_history.owner_move_phases(text)
        done_ids.update((path, phase["id"]) for phase in phases if phase["done"])
        standing = _standing(text)
        if not open_sections and not standing:
            continue
        title = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        plan = add(Source.PLAN, path, 1, title[1].strip() if title else path.stem)
        if standing:
            style_plans.add(plan)
        for order, phase in enumerate(phases, 1):
            if not phase["done"]:
                deps = dict.fromkeys(dep for dep in phase.get("depends_on", ()) if dep != phase["id"])
                condition = re.sub(r"\([^)]*\bis met:[^)]*\)\s*", "", phase.get("waits_for", "")).strip()
                after = ", ".join(deps)
                if condition:
                    after = (after + "; " if after else "") + f"Waits for {condition.rstrip(' .')}"
                _ = add(Source.PHASE, path, order, phase["title"], after, phase=phase["id"], plan=plan,
                        no_status=phase["id"] in no_status)
        sibling = path.with_name(re.sub(r"[^a-z0-9]+", "-", path.stem.lower()).strip("-") + "-next.md")
        if sibling in siblings:
            continue
        siblings.add(sibling)
        if not sibling.exists():
            absent.append(sibling)
        else:
            for order, (words, done) in enumerate(_next_words(sibling.read_text()), 1):
                _ = add(Source.NEXT, sibling, order, words, done=done)

    if isinstance(owner.run, staff.OpenRun):
        add_ons = (owner.run.path / "next_items_pending.md", *add_ons)
    add_ons = tuple(dict.fromkeys(doc.expanduser().resolve() for doc in add_ons))
    for path in add_ons:
        if not path.exists():
            absent.append(path)
        else:
            for order, words in enumerate(_add_on_words(path.read_text()), 1):
                _ = add(Source.ADD_ON, path, order, words)
    return Sources(tuple(entries), tuple(absent), plans, add_ons, frozenset(style_plans), frozenset(done_ids))


def _standing(text: str) -> bool:
    return "> **Standing:** style_plan.py" in text.split("## Phase", 1)[0]


def _facts(owner: staff.StaffRow, keeper: staff.StaffId, sources: Sources,
           items: tuple[list_records.ListItem, ...]) -> ListFacts:
    named: dict[str, int] = {}
    phase_items: dict[str, int] = {}
    waits: dict[str, Wait] = {}
    phases: dict[tuple[Path, str], str] = {}
    for entry in sources.entries:
        if entry.source is Source.PHASE:
            phases[entry.path, entry.phase] = entry.key
        if entry.source in (Source.QUEUE, Source.PHASE):
            found = (unit_queue_list.named_item(keeper, entry.phase) if entry.phase else None)
            found = found or unit_queue_list.named_item(keeper, entry.words)
            if found is not None:
                if entry.source is Source.PHASE:
                    phase_items[entry.key] = found.number
                else:
                    named[entry.key] = found.number

    counts = Counter(phase_items.values())
    named.update((key, number) for key, number in phase_items.items() if counts[number] == 1)

    for entry in sources.entries:
        if not entry.after:
            continue
        if entry.source is Source.PHASE:
            deps, marker, condition = entry.after.partition("Waits for ")
            deps = deps.removesuffix("; ")
            links = tuple(phases[entry.path, dep] for dep in deps.split(", ") if (entry.path, dep) in phases)
            waits[entry.key] = Wait(entries=links, words=marker + condition)
            continue
        unit, slash, phase = entry.after.partition("/")
        if slash and unit in (owner.name, owner.id):
            candidates: list[str] = []
            for path in sources.plans:
                if (path, phase) in sources.done:
                    waits[entry.key] = Wait()
                    break
                if key := phases.get((path, phase)):
                    candidates.append(key)
            if candidates:
                waits[entry.key] = Wait(entries=tuple(candidates))
            if entry.key in waits:
                continue
        work = unit_queue_list.after_work(owner, keeper, entry.after)
        waits[entry.key] = Wait(items=work.items, words=work.words)
    style = min(style_item.style_item_numbers(items).get(owner.id, ()), default=None) if sources.style_plans else None
    return ListFacts(named, waits, sources.style_plans, style)


def mapping_path(owner: staff.StaffId) -> Path:
    return Path(os.environ.get("OWNER_MOVE_STATE_DIR", "~/.local/state/owner-move")).expanduser() / f"{owner}.json"


# Each tag names a type in this file. Nested records load before their parent.
_RECORDS: dict[str, Callable[..., object]] = {
    kind.__name__: kind for kind in (OwnerMapping, ListFacts, Entry, Reviewed, Drop, NateApproval, Keep, AddOnKeep, Wait, UseItem, NewItem,
                                     NotMoved, NewProposal, MakePlan, AddToPlan, FoundQuestion, RemovalQuestion,
                                     StyleTeamItem, owner_report.OwnerReportEntry, owner_report.UnitMatch)
}


def _encode(value: object) -> object:
    if isinstance(value, frozenset):
        return sorted(cast(frozenset[str], value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, NotReviewed):
        return {"type": "NotReviewed"}
    if isinstance(value, staff.StaffRow):
        return {"type": "StaffRow", "staff": value.to_json()}
    return {"type": type(value).__name__, **cast(dict[str, object], vars(value))}


def _decode(fields: dict[str, object]) -> object:
    tag = fields.get("type")
    if tag == "NotReviewed":
        return NotReviewed.NOT_REVIEWED
    if tag == "StaffRow":
        return staff.StaffRow.from_json(fields["staff"])
    if not isinstance(tag, str) or tag not in _RECORDS:
        return fields
    del fields["type"]
    if tag == "Entry":
        fields.update(path=Path(str(fields["path"])), source=Source(fields["source"]))
    elif tag == "AddOnKeep":
        fields.update(action=Action(fields["action"]), answer=Answer(fields["answer"]))
    elif tag == "NateApproval":
        fields["said"] = datetime.fromisoformat(str(fields["said"]))
    elif tag == "NewItem":
        fields["state"] = ItemState(fields["state"])
    elif tag == "OwnerMapping":
        for key in ("absent", "plans", "add_ons"):
            fields[key] = tuple(Path(path) for path in cast(list[str], fields.get(key, [])))
    elif tag == "ListFacts":
        fields["style_plans"] = frozenset(cast(list[str], fields["style_plans"]))
    elif tag == "UnitMatch":
        fields["meaning"] = owner_report.UnitMeaning(fields["meaning"])
    elif tag == "OwnerReportEntry" and fields["owner"] in list_records.UnassignedOwner:
        fields["owner"] = list_records.UnassignedOwner(fields["owner"])
    for key, value in fields.items():
        if isinstance(value, list):
            fields[key] = tuple(cast(list[object], value))
    return _RECORDS[tag](**fields)


def load(owner: staff.StaffId) -> OwnerMapping:
    return cast(OwnerMapping, json.loads(mapping_path(owner).read_text(), object_hook=_decode))


def _save(mapping: OwnerMapping) -> OwnerMapping:
    path = mapping_path(mapping.owner)
    atomic_file.write_text_atomic(path, json.dumps(mapping, default=_encode, ensure_ascii=False, indent=2) + "\n")
    return mapping


def current(owner: staff.StaffRow, *, plans: tuple[Path, ...] = (), add_ons: tuple[Path, ...] = ()) -> OwnerMapping:
    """Read recorded and saved sources without writing a mapping."""
    reviews: dict[str, Review] = {}
    if mapping_path(owner.id).exists():
        previous = load(owner.id)
        plans = (*previous.plans, *plans)
        add_ons = (*previous.add_ons, *add_ons)
        reviews = {row.entry.key: row.review for row in previous.reviewed}
    sources = read_sources(owner, plans=plans, add_ons=add_ons)
    reviewed = tuple(Reviewed(entry, reviews.get(entry.key, NotReviewed.NOT_REVIEWED)) for entry in sources.entries)
    members = staff.local_snapshot()
    keeper = the_list.report_route(owner.id, members).keeper
    items = tuple(row.item for row in list_records.scan_list_records())
    rows = tuple(row for row in owner_report.owner_report(items, members).entries
                 if isinstance(row.match.row, staff.StaffRow) and row.match.row.id == owner.id)
    facts = _facts(owner, keeper, sources, items)
    return OwnerMapping(owner.id, reviewed, classify(reviewed, facts), sources.absent, rows,
                        sources.plans, sources.add_ons, facts)


def make(owner: staff.StaffRow, *, plans: tuple[Path, ...] = (), add_ons: tuple[Path, ...] = ()) -> OwnerMapping:
    path = mapping_path(owner.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        return _save(current(owner, plans=plans, add_ons=add_ons))


def _owner(reference: str) -> staff.StaffRow:
    members = staff.local_snapshot()
    row = members.resolve_member_reference(reference)
    if isinstance(row, staff.StaffRow):
        return row
    if member := members.by_path(reference):
        return member
    raise ValueError(f"{reference}: {row.value}")


def mark(owner: staff.StaffId, key: str, review: Review) -> OwnerMapping:
    return _mark(owner, {key: review})


def _mark(owner: staff.StaffId, changes: Mapping[str, Review]) -> OwnerMapping:
    with file_lock.exclusive(mapping_path(owner).with_suffix(".lock")):
        mapping = load(owner)
        for key in changes:
            if key not in mapping.results:
                raise ValueError(f"Unknown entry {key}.")
        reviewed = tuple(Reviewed(row.entry, changes.get(row.entry.key, row.review)) for row in mapping.reviewed)
        return _save(replace(mapping, reviewed=reviewed, results=classify(reviewed, mapping.facts)))


def _show(mapping: OwnerMapping) -> None:
    counts = Counter("not reviewed" if isinstance(row.review, NotReviewed) else
                     "drop" if isinstance(row.review, Drop) else "keep" for row in mapping.reviewed)
    print(f"{len(mapping.reviewed)} entries, {counts['not reviewed']} not reviewed, "
          + f"{counts['keep']} keep, {counts['drop']} drop, {len(mapping.absent)} not found, "
          + f"{len(mapping.unit_rows)} Unit rows")
    for row in sorted(mapping.reviewed, key=lambda row: not isinstance(row.review, NotReviewed)):
        entry, review = row.entry, row.review
        mark_text = "not reviewed" if isinstance(review, NotReviewed) else "drop" if isinstance(review, Drop) else "keep"
        result = mapping.results[entry.key]
        outcome = result.value if isinstance(result, NotReviewed) else str(result)
        after = f" (after {entry.after})" if entry.after else ""
        words = " ".join((entry.words + after).split())
        note = " (no status, read as open)" if entry.no_status else ""
        print(f"{entry.key} | {mark_text} | {outcome} | {words}{note}")
    for path in mapping.absent:
        print(f"not found | {path}")
    for item in mapping.unit_rows:
        print(f"Unit {item.unit} | L{item.number} | owner {item.owner} | producer {item.producer} | {item.title}")


@dataclass
class Arguments(argparse.Namespace):
    command: str = ""
    owner: str = ""
    plan: list[Path] = field(default_factory=list)
    add_ons: list[Path] = field(default_factory=list)
    entry: list[str] = field(default_factory=list)
    mark: str = ""
    reason: str = ""
    item: int | None = None
    proof: bool = False
    approval: str = ""
    working: bool = False
    approved: str = ""
    approved_at: datetime | None = None
    action: Action = Action.ADD
    answer: Answer = Answer.NONE
    target: str = ""
    same_as: str = ""
    finished: bool = False
    ask_on: int | None = None
    recommend: str = ""
    done_when: str = ""


def _review(args: Arguments, key: str) -> Review:
    if args.mark == "drop":
        if not args.reason.strip():
            raise ValueError("Give the reason for the drop with --reason.")
        return Drop(args.reason)
    if key.startswith(f"{Source.ADD_ON}-"):
        return AddOnKeep(args.action, args.answer, args.target, args.same_as, args.finished,
                         args.ask_on, args.recommend, args.done_when)
    if args.approval and key.startswith(f"{Source.PLAN}-"):
        raise ValueError("Use --approved and --approved-at for the words of nate about a plan. --approval is for other work.")
    approved = None
    if args.approved or args.approved_at is not None:
        if not key.startswith(f"{Source.PLAN}-"):
            raise ValueError("Use --approved only for a plan.")
        if not args.approved.strip() or args.approved_at is None or args.approved_at.tzinfo is None:
            raise ValueError("Give the exact words of nate with --approved, and their time and zone with --approved-at.")
        approved = NateApproval(args.approved, args.approved_at)
    return Keep(args.item, args.proof, args.approval, args.working, approved)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("read")
    edit = commands.add_parser("mark")
    for command in (read, edit, commands.add_parser("show")):
        _ = command.add_argument("owner")
    for option in ("--plan", "--add-ons"):
        _ = read.add_argument(option, action="append", type=Path, default=[])
    _ = edit.add_argument("entry", nargs="+")
    _ = edit.add_argument("mark", choices=("keep", "drop"))
    for option in ("--reason", "--approval", "--approved", "--target", "--same-as", "--recommend", "--done-when"):
        _ = edit.add_argument(option, default="")
    for option in ("--item", "--ask-on"):
        _ = edit.add_argument(option, type=int)
    _ = edit.add_argument("--approved-at", type=datetime.fromisoformat)
    for option in ("--proof", "--working", "--finished"):
        _ = edit.add_argument(option, action="store_true")
    _ = edit.add_argument("--action", type=Action, default=Action.ADD)
    _ = edit.add_argument("--answer", type=Answer, default=Answer.NONE)
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        owner = _owner(args.owner)
        if args.command == "read":
            previous = load(owner.id).reviewed if mapping_path(owner.id).exists() else ()
            mapping = make(owner, plans=tuple(args.plan), add_ons=tuple(args.add_ons))
            old = {row.entry.key for row in previous}
            for row in previous:
                if row.entry.key not in mapping.results:
                    print(f"gone {row.entry.key} {row.entry.words}")
            for row in mapping.reviewed:
                if row.entry.key not in old:
                    print(f"new {row.entry.key} {row.entry.words}")
        elif args.command == "mark":
            mapping = _mark(owner.id, {key: _review(args, key) for key in args.entry})
        else:
            mapping = load(owner.id)
        _show(mapping)
        return 0
    except (OSError, ValueError) as error:
        print(f"owner_mapping: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
