"""Plan and apply the List 2304 removal of obsolete proposals and duplicate changes.

Run python -m scripts.production.obsolete_records plan PLAN.json.
Use import-closed to publish only the Closed items. Use apply to complete the plan.
Plan numbers are estimates. The first write reserves the current free numbers in date order.
Use the same private file for each step and for retries.
"""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import TypedDict, cast

from scripts.list_stop.admission import admitted
from scripts.lib import atomic_file, conf
from scripts.production import change_review as tables
from scripts.production import investigation, issues, list_records, proposal_issue, record_store, staff, the_list
from scripts.production import update_registration
from scripts.production.list_destination import ListDestination
from scripts.review_links import item_links, new_item_dialog, review_page

# Use the same table format, locks and writer as change_review.
from scripts.production.change_review import (
    _list_lock, _table, _table_cells, _write_review_table,  # pyright: ignore[reportPrivateUsage]
)
from scripts.production.the_list import _closed_item, _new_item  # pyright: ignore[reportPrivateUsage]


class Group(StrEnum):
    LINKED = "one decision with an item"
    NEW = "one decision without an item"
    SPLIT = "several decisions"
    DUPLICATE = "duplicate proposal"
    CHANGE = "duplicate change"


EXPECTED = dict(zip(Group, (124, 259, 98, 6, 18), strict=True))
INCOMPLETE = frozenset("P62 P66 P71 P76 P118 P135 P161 P263 P293 P611 P625".split())
DUPLICATES = frozenset("P41 P44 P45 P49 P266 P269".split())
APPROVED_CHANGES = {f"cargo-liner/C{n}" for n in (*range(94, 100), 191)} | {
    f"linus/C{n}" for n in (31, 115, 118, 248, 308, 410, 480, 517, 1753, 1755, 1797)}
SOURCE = the_list.CLOSED_IMPORT_SOURCE
DUPLICATE = re.compile(r"\b(?:duplicate of |duplicate row: |same change as )(C[1-9][0-9]*)\b", re.I)


@dataclass(frozen=True)
class Destination:
    key: str
    number: int
    keeper: staff.StaffId
    create: bool
    title: str
    opened: str
    closed: str
    owner: staff.StaffId
    kind: list_records.ItemType = list_records.ItemType.TASK


@dataclass(frozen=True)
class Removal:
    group: Group
    identity: str
    key: str
    file: str
    destination: Destination
    # The original text lets a resume check the same plan after an interrupted removal.
    original: str


@dataclass(frozen=True)
class Plan:
    before: dict[str, int]
    after: dict[str, int]
    keep: dict[str, str]
    removals: list[Removal]
    imports: list[Destination]

    def numbered(self, numbers: list[int]) -> Plan:
        """Use the same allocation for the records and all links to them."""
        imports = [replace(dest, number=number) for dest, number in zip(self.imports, numbers, strict=True)]
        assigned = {dest.key: dest for dest in imports}
        removals = [replace(entry, destination=assigned[entry.destination.key]) if entry.destination.create else entry
                    for entry in self.removals]
        return replace(self, imports=imports, removals=removals)

    def encode(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


@dataclass(frozen=True)
class Change:
    path: Path
    line: str
    fields: dict[str, str]


def reviewed(path: Path, lines: list[str]) -> tuple[list[str], range]:
    columns, first, end = _table(path, lines, tables.REVIEWED)
    return columns, range(first, end)


def read_changes(folder: Path, removed: dict[str, str]) -> tuple[dict[str, Change], int]:
    rows: dict[str, Change] = {}
    count = 0
    for path in sorted(folder.glob(tables.PREFIX + "*.md")):
        if path.is_symlink():
            raise ValueError(f"Unexpected link: {path}")
        lines = path.read_bytes().decode().splitlines(keepends=True)
        owner = path.stem.removeprefix(tables.PREFIX)
        _, first, end = _table(path, lines, tables.SECTION)
        pending = {tables.row_id(line) for line in lines[first:end]}
        columns, indexes = reviewed(path, lines)
        count += end - first + len(indexes)
        for index in indexes:
            line = lines[index]
            key = owner + "/" + tables.row_id(line)
            if key in rows:
                raise ValueError(f"Repeated change {key}")
            rows[key] = Change(path, line, dict(zip(columns, _table_cells(line, columns), strict=True)))
        for key, line in removed.items():
            if key.startswith(owner + "/") and key not in rows:
                if key.split("/")[1] in pending or key != owner + "/" + tables.row_id(line):
                    raise ValueError(f"Changed row {key}")
                rows[key] = Change(path, line, dict(zip(columns, _table_cells(line, columns), strict=True)))
                count += 1
    return rows, count


def check_ids(label: str, actual: set[str], expected: set[str] | frozenset[str]) -> None:
    if actual != expected:
        raise ValueError(f"{label}: missing {sorted(expected - actual)}, unexpected {sorted(actual - expected)}")


def build_plan(docs: Path, ledger: Path, previous: list[Removal], first_number: int,
               planned: frozenset[str]) -> Plan:
    keeper = the_list.change_backfill_keeper()
    records = the_list.change_item_records()
    links: dict[str, list[list_records.ScannedListRow]] = {}
    for row in records.values():
        for key in row.item.reviews:
            links.setdefault(key, []).append(row)
    saved_links = review_page.saved_item_links([
        the_list.ListReviewRow(row.keeper, row.item, the_list.original_question_link(row.item))
        for row in records.values()], ())
    prior = {entry.key: entry for entry in previous}
    changes, change_count = read_changes(docs / "change-review", {
        entry.key: entry.original for entry in previous if entry.group is Group.CHANGE})
    folder = docs / "issues"
    proposals: dict[str, issues.Issue] = {}
    originals: dict[str, str] = {}
    for path in sorted(folder.glob("*.md")):
        if path.is_symlink():
            raise ValueError(f"Unexpected link: {path}")
        text = path.read_bytes().decode()
        if "\nproposal_id:" in text:
            originals[path.name] = text
    for entry in previous:
        if entry.group is not Group.CHANGE:
            path = Path(entry.file)
            if path.parent != folder or path.is_symlink():
                raise ValueError(f"Unexpected proposal path {path}")
            if not path.exists():
                originals[path.name] = entry.original
    for name, text in sorted(originals.items()):
        issue = issues.Issue(folder / name, issues.issue_text_header(text).decoded_fields())
        if issue.value("proposal_id"):
            proposals[name] = issue
    if len({issue.value("proposal_id") for issue in proposals.values()}) != len(proposals):
        raise ValueError("Repeated proposal number")
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        findings = cast(list[tuple[str, str, str]], db.execute(
            "SELECT finding_id, proposal, moved_from FROM held_findings WHERE proposal != ''").fetchall())
    roots = {Path(target).parent for _, target, source in findings if source and Path(source).name in proposals}
    if len(roots) != 1:
        raise ValueError(f"Expected one issue folder in the ledger, got {roots}")
    # The copied ledger and the copied List retain the original absolute keys.
    vault, = roots
    moves = {identity: (Path(target), Path(source)) for identity, target, source in findings}
    if len(moves) != len(findings):
        raise ValueError("Repeated finding in the ledger")
    keep: dict[str, str] = {}
    destinations: dict[str, Destination] = {}
    removals: list[Removal] = []

    def destination(key: str, title: str, opened: str, closed: str, owner: str,
                    kind: list_records.ItemType = list_records.ItemType.TASK) -> Destination:
        if key in destinations:
            return destinations[key]
        existing = links.get(key, [])
        if existing:
            row, = existing
            create = key in planned and row.item.log[0].source == SOURCE
            number, holder = row.item.number, row.keeper
        else:
            if not closed or not opened:
                raise ValueError(f"{key}: no dates for a Closed item")
            create = True
            number, holder = 0, keeper
        dest = Destination(key, number, holder, create, title, opened, closed, staff.StaffId(owner or keeper), kind)
        destinations[key] = dest
        return dest

    def decision(target: Path) -> Destination:
        if target.parent != vault:
            raise ValueError(f"Unknown decision {target}")
        issue = proposals[target.name]
        return destination(f"proposal/{target}", target.stem, issue.value("date_created"), issue.value("date_closed"),
                           issue.value("proposed_by"), list_records.ItemType.PROPOSAL)

    def original_change(key: str) -> Destination:
        fields = changes[key].fields
        day = fields["Date"]
        start = fields.get("Merged", "").split(" ")[0] or day
        return destination(key, fields["Change"], start, day, fields.get("Producer", ""))

    def add_proposal(issue: issues.Issue, group: Group, dest: Destination) -> None:
        key = f"proposal/{vault / issue.path.name}"
        removals.append(Removal(group, issue.value("proposal_id"), key, str(issue.path), dest, originals[issue.path.name]))

    named: set[str] = set()
    duplicate_findings: set[str] = set()
    for issue in proposals.values():
        reason = issue.value("reason")
        if issue.value("status") != "closed" or not reason.startswith("duplicate of "):
            continue
        named.update(m[1] + ".md" for m in re.finditer(r"\[\[([^]]+)\]\]", reason))
        ids = [m[0] for m in re.finditer(r"\b[0-9a-f]{16}\b", reason)]
        duplicate_findings.update(ids)
        target, = {moves[finding][0] for finding in ids}
        if proposals[target.name].value("proposal_id") != "P570":
            raise ValueError(f"Unexpected duplicate destination {target}")
        add_proposal(issue, Group.DUPLICATE, decision(target))
    incomplete: set[str] = set()
    def rank(path: Path) -> tuple[int, str, int]:
        target = proposals[path.name]
        return counts[path], target.value("date_created"), int(target.value("proposal_id")[1:])

    for name, issue in proposals.items():
        identity = issue.value("proposal_id")
        if issue.value("status") != "closed" or not issue.value("reason").startswith("merged into "):
            continue
        if name in named or identity == "P473":
            keep[identity] = "another record names this proposal"
            continue
        ids = issue.fields.get("style_findings", [])
        counts = Counter(moves[f][0] for f in ids if f in moves and moves[f][1] == vault / name)
        if not counts or counts.total() != len(ids):
            incomplete.add(identity)
            keep[identity] = "incomplete move"
            continue
        dest = decision(max(counts, key=rank))
        group = Group.SPLIT if len(counts) > 1 else Group.NEW if dest.create else Group.LINKED
        add_proposal(issue, group, dest)
    for key, change in sorted(changes.items()):
        verdict = change.fields["Verdict"]
        if verdict.lower().startswith("obsolete"):
            keep[key] = "obsolete verdict"
            continue
        match = DUPLICATE.search(verdict)
        if not match:
            continue
        if key not in APPROVED_CHANGES:
            keep[key] = "outside the approval"
            continue
        if change.fields.get("Review log") or change.fields.get("Item") or change.fields.get("Image"):
            raise ValueError(f"{key}: the duplicate has evidence or an item")
        original = key.split("/")[0] + "/" + match[1]
        dest = original_change(original)
        removals.append(Removal(Group.CHANGE, key, key, str(change.path), dest, change.line))
    totals = Counter(entry.group for entry in removals)
    differences = [f"{group}: expected {expected}, got {totals[group]}" for group, expected in EXPECTED.items()
                   if totals[group] != expected]
    if differences:
        raise ValueError(", ".join(differences))
    if len(duplicate_findings) != 9:
        raise ValueError("Expected nine duplicate findings")
    check_ids("incomplete moves", incomplete, INCOMPLETE)
    check_ids("duplicates", {e.identity for e in removals if e.group is Group.DUPLICATE}, DUPLICATES)
    check_ids("changes", {e.key for e in removals if e.group is Group.CHANGE}, APPROVED_CHANGES)
    if len(named) != 7 or not all(proposals[name].value("proposal_id") in keep for name in named) or "P473" not in keep:
        raise ValueError("The protected proposals changed")
    if sum(reason == "obsolete verdict" for reason in keep.values()) != 29:
        raise ValueError("Expected 29 obsolete verdicts")
    removals.sort(key=lambda e: (list(Group).index(e.group), e.key))
    if len({e.key for e in removals}) != len(removals):
        raise ValueError("Repeated removal")
    excluded = (saved_links.keys() - planned) | {entry.key for entry in removals}
    for name, issue in proposals.items():
        if issue.value("status") == "closed" and f"proposal/{vault / name}" not in excluded:
            _ = decision(vault / name)
    for key, change in changes.items():
        if key not in excluded and not change.fields.get("Item"):
            _ = original_change(key)
    for path in sorted(record_store.state_root().glob("*/investigations/*.md")):
        report = investigation.read_review_record(path)
        key = investigation.investigation_record_key(report)
        if (report.state is investigation.InvestigationState.READ and key not in excluded
                and report.list_destination is investigation.NoListDestination.ABSENT
                and report.submission_scope not in saved_links):
            kind = (list_records.ItemType.BUG if report.kind is investigation.InvestigationKind.BUG
                    else list_records.ItemType.INVESTIGATION)
            _ = destination(key, report.title, report.filed, report.read, report.owner, kind)

    imports = sorted((dest for dest in destinations.values() if dest.create),
                     key=lambda dest: (instant(dest.opened), dest.key))
    for entry in removals:
        if entry.identity in keep or entry.key in destinations:
            raise ValueError(f"Protected record {entry.identity}")
        for row in links.get(entry.key, []):
            if entry.key not in prior or row.item.number != entry.destination.number:
                raise ValueError(f"{entry.key} already belongs to {row.item.id}")
    before = {"proposals": len(proposals), "changes": change_count}
    after = {"proposals": len(proposals) - len(removals) + totals[Group.CHANGE], "changes": change_count - totals[Group.CHANGE]}
    plan = Plan(before, after, keep, removals, imports)
    return plan.numbered(list(range(first_number, first_number + len(imports))))


def instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def closed_item(dest: Destination) -> list_records.ListItem:
    start = instant(dest.opened)
    finish = instant(dest.closed)
    if finish < start:
        raise ValueError(f"{dest.key}: finish precedes start")
    item = _new_item(dest.number, dest.title, dest.owner, dest.keeper, SOURCE,
                     {"item_type": dest.kind}, reviews=(dest.key,), requested_by=dest.owner)
    words = "The original record was complete before the import."
    closed = _closed_item(item, finish, words, SOURCE, item.schedule)
    log = tuple(replace(event, time=start) for event in item.log)
    event = list_records.ItemChange(finish, list_records.FieldChange("Closed", {"closing_words": words}), SOURCE)
    result = replace(closed, opened=start, updated=finish, unread_since=list_records.NoTimestamp.UNSET, log=(*log, event))
    list_records.validate_item(result)
    return result


def import_closed(plan: Plan, path: Path) -> Plan:
    if not plan.imports:
        return plan
    keeper = plan.imports[0].keeper
    store = list_records.item_store(keeper)
    receipt = path.with_name(path.name + ".reserved")
    keys = [dest.key for dest in plan.imports]
    with the_list.lock_change_backfill():
        if keeper != the_list.change_backfill_keeper():
            raise ValueError("The List keeper changed")
        folder = str(store.folder().resolve())
        records = the_list.change_item_records()
        wanted = set(keys)
        existing = {key: row.item.number for row in records.values() for key in row.item.reviews if key in wanted}
        if receipt.exists():
            data = cast(object, json.loads(receipt.read_text()))
            if isinstance(data, list):
                # The first format has no store path. Trust only numbers already present in this store.
                if len(existing) != len(keys) or data != [keeper, [existing[key] for key in keys], keys]:
                    raise ValueError("Cannot verify the old reservation in this store")
                numbers = [existing[key] for key in keys]
            elif isinstance(data, dict):
                saved = cast(dict[str, object], data)
                if saved.get("folder") != folder or saved.get("keys") != keys:
                    raise ValueError("The saved reservation differs from the store or plan")
                numbers = cast(list[int], saved["numbers"])
            else:
                raise ValueError("Invalid List reservation")
            if (len(numbers) != len(keys) or numbers != sorted(set(numbers))
                    or numbers[0] < 1 or store.next_number() <= numbers[-1]):
                raise ValueError("Invalid saved List numbers")
            for key, number in zip(keys, numbers, strict=True):
                if existing.get(key, number) != number or (f"L{number}" in records and key not in existing):
                    raise ValueError(f"{key}: L{number} no longer matches the reservation")
        else:
            if existing:
                raise ValueError("An import already has a List item without a reservation")
            numbers = the_list.reserve_change_backfill_numbers(keeper, len(keys), records.keys())
            batch = json.dumps({"folder": folder, "keys": keys, "numbers": numbers})
            if not atomic_file.create_text_atomic(receipt, batch):
                raise ValueError("The reservation already exists")
        allocated = plan.numbered(numbers)
        print(f"{len(numbers)} Closed items, L{numbers[0]} to L{numbers[-1]}")
        for dest in allocated.imports:
            target = store.path(f"L{dest.number}")
            if target.is_symlink():
                raise ValueError(f"Unexpected link: {target}")
            if not target.exists():
                the_list.save_item(store, closed_item(dest))
            _ = ensure_destination(dest)
    return allocated


def ensure_destination(dest: Destination) -> list_records.ListItem:
    identity = f"L{dest.number}"
    saved = list_records.load(dest.keeper, identity)
    if dest.key not in saved.reviews:
        raise ValueError(f"{identity}: missing original {dest.key}")
    if dest.create and (saved.log[0].source != SOURCE or saved.opened != instant(dest.opened)
                        or saved.closed != instant(dest.closed) or saved.title != dest.title
                        or saved.state is not list_records.ItemState.CLOSED or saved.marks
                        or saved.unread_at is not list_records.NoTimestamp.UNSET):
        raise ValueError(f"{identity}: expected a read Closed item")
    return saved


def verify(entry: Removal) -> None:
    dest = entry.destination
    saved = list_records.load(dest.keeper, f"L{dest.number}")
    row = the_list.ListReviewRow(dest.keeper, saved, the_list.original_question_link(saved))
    links = review_page.saved_item_links([row], ())
    if (entry.key not in saved.reviews or dest.key not in saved.reviews
            or not links.get(entry.key) or links[entry.key] != links.get(dest.key)):
        raise ValueError(f"{entry.key}: no saved link to {saved.id}")


def link_all(plan: Plan) -> None:
    groups: dict[Destination, list[str]] = {}
    for entry in plan.removals:
        groups.setdefault(entry.destination, []).append(entry.key)
    for dest, keys in groups.items():
        item = ensure_destination(dest)
        missing = [key for key in keys if key not in item.reviews]
        if missing:
            _ = the_list.link(dest.keeper, item.id, missing, source=SOURCE)
    for entry in plan.removals:
        verify(entry)
    verify_links(plan, include_removed=True)


def verify_links(plan: Plan, *, include_removed: bool) -> None:
    records = the_list.change_item_records()
    links = review_page.saved_item_links([
        the_list.ListReviewRow(row.keeper, row.item, the_list.original_question_link(row.item))
        for row in records.values()], ())
    for dest in plan.imports:
        if not links.get(dest.key) or dest.key not in records[f"L{dest.number}"].item.reviews:
            raise ValueError(f"{dest.key}: missing link to L{dest.number}")
    if include_removed:
        for entry in plan.removals:
            if not links.get(entry.key) or links[entry.key] != links.get(entry.destination.key):
                raise ValueError(f"{entry.key}: the old link has the wrong destination")


def remove(entry: Removal) -> bool:
    path = Path(entry.file)
    change = entry.group is Group.CHANGE
    with _list_lock(path) if change else proposal_issue.issue_lock(path):
        if path.is_symlink():
            raise ValueError(f"Unexpected link: {path}")
        lines: list[str] = []
        if change:
            lines = path.read_bytes().decode().splitlines(keepends=True)
            _, indexes = reviewed(path, lines)
            matches = [i for i in indexes if tables.row_id(lines[i]) == entry.key.split("/")[1]]
            exists = bool(matches)
            if exists:
                index, = matches
                if lines[index] != entry.original:
                    raise ValueError(f"{entry.key}: row changed")
                del lines[index]
        else:
            exists = path.exists()
            if exists and path.read_bytes() != entry.original.encode():
                raise ValueError(f"{entry.key}: proposal changed")
        if not exists:
            verify(entry)
            return False
        dest = entry.destination
        with record_store.list_destination_lock():
            item = ensure_destination(dest)
            with the_list.locked_item(dest.keeper, item.id):
                verify(entry)
                if change:
                    _write_review_table(path, "".join(lines))
                else:
                    path.unlink()
                    atomic_file.sync_folder(path.parent)
        return True


def read_plan(path: Path) -> list[Removal]:
    document = cast(dict[str, list[dict[str, object]]], json.loads(path.read_text()))
    result: list[Removal] = []
    for row in document["removals"]:
        dest = cast(dict[str, object], row["destination"])
        result.append(Removal(Group(str(row["group"])), str(row["identity"]), str(row["key"]), str(row["file"]),
                              Destination(str(dest["key"]), int(str(dest["number"])), staff.StaffId(str(dest["keeper"])),
                                          dest["create"] is True, str(dest["title"]), str(dest["opened"]),
                                          str(dest["closed"]), staff.StaffId(str(dest["owner"])),
                                          list_records.ItemType(str(dest["kind"]))), str(row["original"])))
    return result


def run(path: Path, *, apply: bool, import_only: bool = False) -> int:
    previous = read_plan(path) if apply else []
    keeper = the_list.change_backfill_keeper()
    imports = cast(dict[str, list[dict[str, object]]], json.loads(path.read_text()))["imports"] if apply else []
    first = int(str(imports[0]["number"])) if imports else list_records.item_store(keeper).next_number()
    plan = build_plan(Path.home() / "rust/hanadocs", Path.home() / ".local/state/style/cargo-liner/ledger.sqlite",
                      previous, first, frozenset(str(dest["key"]) for dest in imports))
    for dest in plan.imports:
        _ = closed_item(dest)
    print(f"{plan.before} -> {plan.after}")
    if not apply:
        if plan.imports:
            print(f"{len(plan.imports)} Closed items, estimated L{first} to L{plan.imports[-1].number}")
        if not atomic_file.create_text_atomic(path, plan.encode()):
            raise ValueError(f"{path} already exists")
        return 0
    saved = cast(dict[str, object], json.loads(path.read_text()))
    current = asdict(plan)
    if any(saved.get(key) != current[key] for key in ("removals", "imports", "keep")):
        raise ValueError("The sources differ from the saved plan")
    plan = import_closed(plan, path)
    if import_only:
        verify_links(plan, include_removed=False)
    else:
        link_all(plan)
    if plan.imports:
        with list_records.item_store(keeper).locked():
            the_list.index_closed_imports(keeper, (f"L{dest.number}" for dest in plan.imports))
    if import_only:
        return 0
    removed = 0
    for entry in plan.removals:
        removed += int(remove(entry))
        if removed and removed % 100 == 0:
            print(f"Removed {removed} records.", flush=True)
    verify_links(plan, include_removed=True)
    print(f"Removed {removed}. Verified {len(plan.removals)} links.")
    return removed


@dataclass(frozen=True)
class OldSource:
    kind: str
    path: Path
    stored: bool = False

    def digest(self, key: str) -> str:
        data = self.path.read_bytes()
        if self.kind == "change":
            identity = key.partition("/")[2]
            rows = [line for line in data.splitlines() if line.startswith(b"|") and
                    line.split(b"|", 2)[1].strip() == identity.encode()]
            if len(rows) != 1:
                raise ValueError(f"Expected one change row for {key}")
            data = rows[0]
        return sha256(data).hexdigest()


@dataclass
class OldRecords:
    sources: dict[str, OldSource]
    rows: dict[str, list_records.ScannedListRow]
    targets: dict[str, list_records.ScannedListRow]
    investigations: tuple[tuple[str, Path, bool], ...] = ()


def old_records() -> OldRecords:
    """Read the records without opening a proof lock or updating an index."""
    return _old_records(list_records.scan_list_records(require_root=True))


def _old_records(scanned: tuple[list_records.ScannedListRow, ...]) -> OldRecords:
    root = record_store.state_root()
    docs = Path.home() / "rust/hanadocs"
    sources: dict[str, OldSource] = {}
    aliases: list[tuple[str, str]] = []
    destinations: list[tuple[str, ListDestination]] = []
    rows: dict[str, list_records.ScannedListRow] = {}
    for row in scanned:
        if row.item.id in rows:
            raise ValueError(f"Ambiguous item {row.item.id}")
        rows[row.item.id] = row
    investigations: list[tuple[str, Path, bool]] = []
    owners = record_store.store_owners(record_store.RecordKind.INVESTIGATION, strict=True)
    paths = (path for owner in owners for path in investigation.review_record_paths(owner, strict=True))
    for path in sorted(paths, key=lambda path: ("archive" in path.relative_to(root).parts, path)):
        fields = {name: value.text for name, value in issues.located_numbered_note(path.read_text()).fields.items()}
        key = f"investigation/{fields['owner']}/{fields['id']}"
        stored = (fields.get("kind") != investigation.InvestigationKind.BUG
                  and fields["state"] == investigation.InvestigationState.READ and not fields.get("list_destination"))
        investigations.append((key, path, fields["state"] != investigation.InvestigationState.READ))
        sources[key] = OldSource("investigation", path, stored)
        if fields.get("list_destination"):
            destinations.append((key, ListDestination.decode(fields["list_destination"])))
        submission = new_item_dialog.decode_submission(fields.get("review_submission", ""))
        if isinstance(submission, new_item_dialog.ReviewSubmission):
            kind = new_item_dialog.SubmissionKind(fields.get("kind", "investigation"))
            aliases.append((key, new_item_dialog.submission_key(kind, staff.StaffId(fields["owner"]),
                                                               fields["id"], submission.request_id)))
    for path in sorted([*root.glob("*/questions/*.md"), *docs.glob("issues/question-*.md")]):
        question = update_registration.read_question_record(path)
        key = update_registration.staff_question_source_key(question)
        if key in sources and not sources[key].stored:
            continue
        sources[key] = OldSource("question", path, question.status == "closed")
        if details := question.item.get("review_submission"):
            request = new_item_dialog.read_submission(details).request_id
            aliases.append((key, "submission/question/" + request))
            aliases.append((key, new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION,
                question.owner, question.item.get("review_id", ""), request)))
    for path in sorted([*root.glob("*/proposals/*.md"), *docs.glob("issues/*.md")]):
        if issues.issue_text_header(path.read_text()).decoded_fields().get("proposal_id"):
            sources[f"proposal/{path}"] = OldSource("proposal", path)
    withdrawn: dict[str, list_records.ScannedListRow] = {}
    try:
        reviews = tables.lists_directory()
    except conf.Unusable:
        reviews = docs / "change-review"
    for path in sorted(reviews.glob(f"{tables.PREFIX}*.md")):
        owner = path.stem.removeprefix(tables.PREFIX)
        lines = path.read_text().splitlines(True)
        for section in (tables.SECTION, tables.REVIEWED):
            columns, start, end = _table(path, lines, section)
            for line in lines[start:end]:
                change = dict(zip(columns, _table_cells(line, columns), strict=True))
                key = owner + "/" + change["#"]
                sources[key] = OldSource("change", path)
                if change.get("Verdict") == tables.WITHDRAWN:
                    number = change.get(tables.ITEM, "").removeprefix("L")
                    if number.isdecimal() and (target := rows.get("L" + number)):
                        withdrawn[key] = target
    ledger = Path.home() / ".local/state/nightly-review/ledger.md"
    if ledger.is_file():
        for index, line in enumerate(ledger.read_text().splitlines()):
            if line.startswith("- "):
                sources[f"efficiency/{ledger}/{index}"] = OldSource("efficiency", ledger)
    for key, alias in aliases:
        _ = sources.setdefault(alias, sources[key])
    for row in scanned:
        origin = row.item.native_question
        if (isinstance(origin, list_records.NativeQuestionItem) and origin.source_key.startswith("submission/question/")
                and row.item.question_registration):
            metadata = update_registration.read_question_metadata(row.item.id, row.item.question_registration)
            request = origin.source_key.rsplit("/", 1)[1]
            aliases.append((origin.source_key, f"question/{metadata.owner}/{row.item.id}.md"))
            aliases.append((origin.source_key, new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION,
                metadata.owner, str(metadata.fields.get("review_id", "")), request)))
    targets = item_links.old_item_targets(rows.values(), aliases, destinations)
    return OldRecords(sources, rows, withdrawn | targets, tuple(investigations))


def destination_map(records: OldRecords) -> str:
    lines = ["kind\tkey\titem\trule"]
    for key in sorted(records.sources.keys() | records.targets.keys()):
        source = records.sources.get(key)
        prefix = key.partition("/")[0]
        kind = source.kind if source else "change" if re.fullmatch(r"[^/]+/[CAD]\d+", key) else prefix
        if row := records.targets.get(key):
            item = row.item.id
            rule = "open" if row.item.state is not list_records.ItemState.CLOSED else "closed"
            rule += ", reviews" if key in row.item.reviews else ", stored link"
            rule += ", latest opening, highest number"
        elif source and source.stored:
            item, rule = "stored, read only", "closed " + source.kind
        else:
            item, rule = "none", "no stored link"
        lines.append("\t".join((kind, key, item, rule)))
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Join:
    kind: str
    key: str
    item: str
    action: str
    reason: str


def joins(path: Path) -> list[Join]:
    lines = path.read_text().splitlines()
    if not lines or lines[0] != "kind\tkey\titem\taction\treason":
        raise ValueError("Expected kind, key, item, action and reason")
    plans: list[Join] = []
    seen: set[str] = set()
    for line in lines[1:]:
        kind, key, item, action, reason = line.split("\t")
        if not reason or key in seen or action != "join" or not re.fullmatch(r"L[1-9]\d*", item):
            raise ValueError(f"Invalid join {line}")
        list_records.validate_review_keys((key,))
        plans.append(Join(kind, key, item, action, reason))
        seen.add(key)
    return plans


def join_source(records: OldRecords, plan: Join) -> OldSource:
    source = records.sources[plan.key]
    if source.kind != plan.kind or source.stored:
        raise ValueError("Wrong kind or stored question")
    return source


class JoinRecovery(TypedDict):
    kind: str
    key: str
    item: str
    keeper: staff.StaffId
    source_path: str
    source_hash: str
    before: str
    linked_before: bool


def checked_joins(records: OldRecords, plans: list[Join], *, show: bool) -> list[JoinRecovery]:
    entries: list[JoinRecovery] = []
    counts: Counter[str] = Counter()
    for plan in plans:
        try:
            row = records.rows[plan.item]
            source = join_source(records, plan)
            path = the_list.change_backfill_item_path(row.keeper, plan.item)
            before = path.read_bytes().decode()
            fields, _ = list_records.item_store(row.keeper).parse_text(plan.item, before)
            links = list_records.read_review_keys(cast(object, json.loads(fields.get("reviews", "[]"))))
            entries.append(JoinRecovery(kind=plan.kind, key=plan.key, item=plan.item, keeper=row.keeper,
                                        source_path=str(source.path), source_hash=source.digest(plan.key),
                                        before=before, linked_before=plan.key in links))
            counts[plan.kind] += 1
            if show:
                print(plan.action, plan.key, plan.item, fields["state"], plan.reason, sep="\t")
        except (KeyError, OSError, ValueError) as error:
            print(plan.key, plan.item, error, file=sys.stderr)
    if show:
        print(f"{len(entries)} joins, {len(plans) - len(entries)} errors", dict(counts))
    return entries


def plan_joins(records: OldRecords, plans: list[Join]) -> int:
    return int(len(checked_joins(records, plans, show=True)) != len(plans))


JOIN_SOURCE = "List 1103"


class LinkHistory(StrEnum):
    OTHER = "No current tool link or manual removal"
    OUR_LINK = "The tool added the current link"
    REMOVED = "Someone removed a link after a join"


def link_history(item: list_records.ListItem, key: str) -> LinkHistory:
    later_change = False
    for entry in reversed(item.log):
        event = entry.what
        if not isinstance(event, list_records.ReviewLinksChanged) or key not in event.keys:
            continue
        if key in item.reviews:
            if entry.source == JOIN_SOURCE and event.action == "Linked reviews":
                return LinkHistory.OUR_LINK
            return LinkHistory.OTHER
        if entry.source == JOIN_SOURCE:
            if not later_change and event.action == "Unlinked reviews":
                return LinkHistory.OTHER
            return LinkHistory.REMOVED
        later_change = True
    return LinkHistory.OTHER


def join_row(entry: JoinRecovery, links: the_list.LockedReviewLinks, *, undo: bool) -> None:
    keeper, identity, key = entry["keeper"], entry["item"], entry["key"]
    item = list_records.load(keeper, identity)
    if undo:
        if not entry["linked_before"] and key in item.reviews and link_history(item, key) is LinkHistory.OUR_LINK:
            _ = the_list.unlink(keeper, identity, [key], source=JOIN_SOURCE, keep_unread=True)
        return
    if key in item.reviews:
        return
    if link_history(item, key) is LinkHistory.REMOVED:
        raise ValueError("Someone removed this link. It stays removed.")
    source = OldSource(entry["kind"], Path(entry["source_path"]))
    if source.digest(key) != entry["source_hash"]:
        raise ValueError("Source changed. Make a new list file with this row.")
    fields, _ = list_records.item_store(keeper).parse_text(identity, entry["before"])
    if (fields["state"] == list_records.ItemState.CLOSED) != (item.state is list_records.ItemState.CLOSED):
        raise ValueError("The open or closed state changed. Make a new list file with this row.")
    _ = the_list.link(keeper, identity, [key], source=JOIN_SOURCE, keep_unread=True, review_links=links)


def run_joins(path: Path, *, undo: bool = False) -> int:
    plans = joins(path)
    journal = path.with_name(path.name + ".recovery.json")
    with the_list.LockedReviewLinks.hold([plan.key for plan in plans]) as links:
        if journal.exists() or undo:
            entries = cast(list[JoinRecovery], json.loads(journal.read_text()))
        else:
            entries = checked_joins(_old_records(links.initial_rows()), plans, show=False)
            if len(entries) != len(plans):
                return 1
            if not atomic_file.create_text_atomic(journal, json.dumps(entries)):
                raise ValueError("Recovery file already exists")
        for plan, entry in zip(plans, entries, strict=True):
            if (plan.key, plan.item, plan.kind) != (entry["key"], entry["item"], entry["kind"]):
                raise ValueError("Join list changed")
        errors = 0
        for entry in reversed(entries) if undo else entries:
            try:
                join_row(entry, links, undo=undo)
            except (OSError, ValueError, KeyError) as error:
                # All remaining links need the same scan.
                if not undo and isinstance(error, list_records.IncompleteListScan):
                    raise
                print(entry["key"], entry["item"], error, file=sys.stderr)
                errors += 1
        return int(bool(errors))


@admitted
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("verb", choices=("plan", "import-closed", "apply", "join-plan", "join-apply",
                                               "join-undo", "destinations"))
    _ = parser.add_argument("file", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        verb = cast(str, args.verb)
        if verb == "destinations":
            print(destination_map(old_records()), end="")
            return 0
        path = cast(Path | None, args.file)
        if path is None:
            parser.error("Supply a file.")
        if verb == "join-plan":
            return plan_joins(old_records(), joins(path))
        if verb in ("join-apply", "join-undo"):
            return run_joins(path, undo=verb == "join-undo")
        _ = run(path, apply=verb != "plan", import_only=verb == "import-closed")
    except (OSError, ValueError, KeyError, sqlite3.Error, tables.ChangeReviewError) as error:
        print(f"obsolete_records: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], lambda _: main()))
