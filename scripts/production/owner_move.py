"""List 1103 Phase 3: give each open item that a showrunner or a producer owns its real owner.

The dry run writes one list for each showrunner or producer that owns open items, and one list of producer fields
that disagree with the producer map. It changes no record. Each holder corrects its list; the write reads the lists.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.list_stop.admission import admitted
from scripts.production import list_records
from scripts.lib import conf
from scripts.production import investigation, producer_map, queue_order, record_store, staff, the_list

# The kinds that the unit field can name. A unit of the item's own holder wins over a unit of the same name elsewhere.
_OWNER_KINDS: tuple[staff.Kind, ...] = ("unit", "showrunner")
# The owners whose items move: each one holds a list.
_HOLDER_KINDS: frozenset[staff.Kind] = frozenset({"showrunner", "producer"})
# Each kind that an Owner cell of a list can name.
_LIST_OWNER_KINDS: tuple[staff.Kind, ...] = ("unit", "showrunner", "producer")
PRODUCERS_FILE = "producers.md"


@dataclass(frozen=True)
class OwnerProposal:
    """One open item of a showrunner or producer, its proposed owner and state, and why the unit field gave no owner."""

    item: list_records.ListItem
    holder: staff.StaffRow
    owner: staff.StaffRow
    state: list_records.ItemState
    note: str


@dataclass(frozen=True)
class ProducerMismatch:
    """An open item whose producer field is not the producer that the map gives for its owner."""

    item: list_records.ListItem
    owner: staff.StaffRow
    mapped: str


MapLookup = Callable[[staff.StaffId, staff.StaffSnapshot], producer_map.MappedProducer | producer_map.NoProducer]


def unit_owner(item: list_records.ListItem, holder: staff.StaffRow,
               members: staff.StaffSnapshot) -> staff.StaffRow | str:
    """The member the unit field names by name or staff id, or the reason it names none."""
    text = item.unit.strip().rstrip(".").strip()
    rows = [row for kind in _OWNER_KINDS for row in staff.active(members, kind)
            if row.name.casefold() == text.casefold() or row.id == text.lower()]
    own = [row for row in rows if holder.id in investigation.owner_chain(row.id, members)]
    match = own or rows
    if len(match) == 1:
        return match[0]
    return f"unit field '{item.unit}' names {'more than one member' if match else 'no active unit'}"


def proposed_state(item: list_records.ListItem, owner: staff.StaffRow, holder: staff.StaffRow) -> list_records.ItemState:
    """Working stays Working. A New item with a new owner goes to Queued. Other states wait for the marks phase."""
    if item.state is list_records.ItemState.NEW and owner != holder:
        return list_records.ItemState.QUEUED
    return item.state


def owner_proposals(items: Iterable[list_records.ListItem], members: staff.StaffSnapshot) -> tuple[OwnerProposal, ...]:
    """Propose an owner for each open item that a showrunner or producer owns: the unit field, else the holder."""
    proposals: list[OwnerProposal] = []
    for item in sorted(items, key=lambda row: row.number):
        if item.state is list_records.ItemState.CLOSED or isinstance(item.owner, list_records.UnassignedOwner):
            continue
        holder = members.by_id(item.owner)
        if holder is None or holder.kind not in _HOLDER_KINDS:
            continue
        found = unit_owner(item, holder, members) if item.unit.strip() else holder
        owner, note = (found, "") if isinstance(found, staff.StaffRow) else (holder, found)
        proposals.append(OwnerProposal(item, holder, owner, proposed_state(item, owner, holder), note))
    return tuple(proposals)


def producer_mismatches(items: Iterable[list_records.ListItem], proposals: Sequence[OwnerProposal],
                        members: staff.StaffSnapshot,
                        lookup: MapLookup = producer_map.producer_for) -> tuple[ProducerMismatch, ...]:
    """List each open item whose producer field disagrees with the map of its owner after the move."""
    moved = {proposal.item.id: proposal.owner for proposal in proposals}
    mismatches: list[ProducerMismatch] = []
    for item in sorted(items, key=lambda row: row.number):
        if item.state is list_records.ItemState.CLOSED or isinstance(item.owner, list_records.UnassignedOwner):
            continue
        owner = moved.get(item.id) or members.by_id(item.owner)
        if owner is None:
            continue
        found = lookup(owner.id, members)
        if isinstance(found, producer_map.MappedProducer):
            if found.producer.id != item.producer:
                mismatches.append(ProducerMismatch(item, owner, found.producer.name))
        elif isinstance(found, producer_map.StaleRow):
            mismatches.append(ProducerMismatch(item, owner, found.reason()))
        else:
            mismatches.append(ProducerMismatch(item, owner, "the map has no producer for this owner"))
    return tuple(mismatches)


def _row(*cells: str) -> str:
    """One table row. A pipe in a title becomes a slash, so the write can read the row back."""
    return "| " + " | ".join(" ".join(cell.replace("|", "/").split()) for cell in cells) + " |"


def owner_cell(owner: staff.StaffRow, members: staff.StaffSnapshot) -> str:
    """The name of the owner, or its path when another active owner has the same name. The write reads both."""
    same = [row for kind in _LIST_OWNER_KINDS for row in staff.active(members, kind)
            if row.name.casefold() == owner.name.casefold()]
    return owner.name if len(same) <= 1 else members.qualified_name(owner)


def holder_list(holder: staff.StaffRow, proposals: Sequence[OwnerProposal], members: staff.StaffSnapshot) -> str:
    """One holder's list. The holder changes the Owner or State cell of a row, and nothing else."""
    lines = [f"# Owner move: {holder.name}", "",
             f"Dry run: {len(proposals)} open items. No record changed.",
             f"Change the Owner cell to a unit, to a showrunner, to {holder.name} or to a producer.",
             "Use the name, or the path (show/unit) when two members have the same name.",
             "Change the State cell to New, Queued or Working. The write keeps the old item order.", "",
             "| Item | Owner | State | Now | Title | Note |", "| --- | --- | --- | --- | --- | --- |"]
    lines.extend(_row(row.item.id, owner_cell(row.owner, members), row.state.value, row.item.state.value, row.item.title, row.note)
                 for row in proposals)
    return "\n".join(lines) + "\n"


def producers_list(mismatches: Sequence[ProducerMismatch], members: staff.StaffSnapshot) -> str:
    """The open items whose producer field disagrees with the producer map. The producer of each item settles it."""
    lines = ["# Producer field and producer map", "",
             f"Dry run: {len(mismatches)} open items. The owner is the owner after the move. No record changed.", "",
             "| Item | Owner | Producer field | Map | Title |", "| --- | --- | --- | --- | --- |"]
    lines.extend(_row(row.item.id, row.owner.name, members.page_name(row.item.producer), row.mapped, row.item.title)
                 for row in mismatches)
    return "\n".join(lines) + "\n"


def dry_run(items: Sequence[list_records.ListItem], members: staff.StaffSnapshot, folder: Path,
            lookup: MapLookup = producer_map.producer_for) -> str:
    """Write each holder's list and the producer list into the folder. Return a count line for each."""
    proposals = owner_proposals(items, members)
    folder.mkdir(parents=True, exist_ok=True)
    summary: list[str] = []
    for holder in sorted({row.holder for row in proposals}, key=lambda row: row.name):
        own = [row for row in proposals if row.holder == holder]
        _ = (folder / f"{holder.name}.md").write_text(holder_list(holder, own, members), encoding="utf-8")
        moved = sum(row.owner != holder for row in own)
        notes = sum(bool(row.note) for row in own)
        summary.append(f"{holder.name}: {len(own)} items, {moved} to another owner, {notes} with a note")
    mismatches = producer_mismatches(items, proposals, members, lookup)
    _ = (folder / PRODUCERS_FILE).write_text(producers_list(mismatches, members), encoding="utf-8")
    summary.append(f"producer field and map disagree: {len(mismatches)} items")
    return "\n".join(summary) + "\n"


WRITE_SOURCE = "owner move (List 1103)"
_ITEM_ID = re.compile(r"L[1-9]\d*")
# The states that a list row can move to Queued. Each other state stays as it is.
_QUEUE_FROM = frozenset({list_records.ItemState.NEW, list_records.ItemState.WORKING})


class OwnerMoveRefused(ValueError):
    """A corrected list has a row that the write cannot apply. The write changes no record."""


@dataclass(frozen=True)
class ListRow:
    """One row of a corrected list: the item, its owner and its state, and a note when the live state changed."""

    item_id: str
    owner: staff.StaffRow
    state: list_records.ItemState
    kept: str = ""


def read_rows(text: str) -> tuple[tuple[str, str, str, str], ...]:
    """Read the Item, Owner, State and Now cells of each item row of one list."""
    rows: list[tuple[str, str, str, str]] = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 4 and _ITEM_ID.fullmatch(cells[0]) is not None:
            rows.append((cells[0], cells[1], cells[2], cells[3]))
    return tuple(rows)


def _list_row(item: list_records.ListItem, owner_name: str, state_name: str, dry_run_state: str,
              members: staff.StaffSnapshot) -> ListRow | str:
    """Check one row. A state that changed after the dry run stays as it is now; the row then sets only the owner."""
    found = producer_map.find_member(owner_name, members, _LIST_OWNER_KINDS)
    if isinstance(found, producer_map.UnknownMember):
        return f"{item.id}: {found.reason(_LIST_OWNER_KINDS)}"
    if item.state.value not in (dry_run_state, state_name):
        return ListRow(item.id, found, item.state,
                       f"{item.id}: {dry_run_state} at the dry run, {item.state.value} now: state kept")
    try:
        state = list_records.ItemState(state_name)
    except ValueError:
        return f"{item.id}: '{state_name}' is not a state"
    if state is not item.state and not (item.state in _QUEUE_FROM and state is list_records.ItemState.QUEUED):
        return f"{item.id}: {item.state.value} cannot become {state.value} in the move"
    return ListRow(item.id, found, state)


class SavedRow(TypedDict):
    id: str
    owner: str
    state: str
    work_group: str


class Backup(TypedDict):
    keeper: str
    rows: list[SavedRow]
    queues: dict[str, list[str]]


def save_backup(keeper: staff.StaffId, rows: Sequence[ListRow], backup: Path) -> None:
    """Save the owner, state and work group of each row, and the queue order of each owner the write can change.

    The file is new: the write never replaces an older backup.
    """
    items = [list_records.load(keeper, row.item_id) for row in rows]
    owners = {str(item.owner) for item in items} | {str(row.owner.id) for row in rows}
    saved: Backup = {
        "keeper": keeper,
        "rows": [{"id": item.id, "owner": str(item.owner), "state": item.state.value, "work_group": item.work_group}
                 for item in items],
        "queues": {owner: list(queue_order.read(staff.StaffId(owner)))
                   for owner in sorted(owners) if owner not in list_records.UnassignedOwner}}
    backup.parent.mkdir(parents=True, exist_ok=True)
    with backup.open("x", encoding="utf-8") as created:
        _ = created.write(json.dumps(saved, indent=1) + "\n")


def restore(backup: Path) -> tuple[str, bool]:
    """Put back the owner, state, work group and queue order that the backup saved.

    Only a Queued state goes back, because the write changes no other state; the result names each other row.
    A row that does not load or that the List refuses stays as it is, and the result gives the reason.
    The second value tells if there is such a row.
    """
    saved = cast(Backup, json.loads(backup.read_text(encoding="utf-8")))
    keeper = staff.StaffId(saved["keeper"])
    owners = states = 0
    kept: list[str] = []
    refused: list[str] = []
    for row in saved["rows"]:
        changes: the_list.ItemChanges = {}
        try:
            item = list_records.load(keeper, row["id"])
            if str(item.owner) != row["owner"]:
                changes["owner"] = (list_records.UnassignedOwner(row["owner"]) if row["owner"] in list_records.UnassignedOwner
                                    else staff.StaffId(row["owner"]))
            if item.state.value != row["state"]:
                if item.state is list_records.ItemState.QUEUED:
                    changes["state"] = list_records.ItemState(row["state"])
                    changes["work_group"] = row["work_group"]
                else:
                    kept.append(f"{item.id}: {row['state']} at the backup, {item.state.value} now: state kept")
            if changes:
                _ = the_list.update(keeper, item.id, changes, source=WRITE_SOURCE)
        except (OSError, list_records.ListError) as error:
            refused.append(f"{row['id']}: not put back. {error}")
            continue
        owners += "owner" in changes
        states += "state" in changes
    for owner, order in saved["queues"].items():
        with queue_order.locked(staff.StaffId(owner)):
            queue_order.write(staff.StaffId(owner), tuple(order))
    return (f"{len(saved['rows'])} rows read, {owners} owners put back, {states} states put back, "
            + f"{len(saved['queues'])} queues put back, {len(kept)} states kept\n"
            + "".join(f"{line}\n" for line in (*kept, *refused)), bool(refused))


def write(keeper: staff.StaffId, folder: Path, members: staff.StaffSnapshot, backup: Path) -> str:
    """Apply the corrected lists. Check every row first; one bad row refuses the write. A rerun changes nothing.

    Before the first change, the write saves the backup; `restore` puts it back.
    A state that changed after the dry run stays as it is; the result names each such row.
    """
    rows: list[ListRow] = []
    faults: list[str] = []
    for path in sorted(folder.glob("*.md")):
        if path.name == PRODUCERS_FILE:
            continue
        for identity, owner_name, state_name, dry_run_state in read_rows(path.read_text(encoding="utf-8")):
            item = list_records.load(keeper, identity)
            if item.state is list_records.ItemState.CLOSED:
                continue
            row = _list_row(item, owner_name, state_name, dry_run_state, members)
            if isinstance(row, str):
                faults.append(f"{path.name}: {row}")
            else:
                rows.append(row)
    if faults:
        raise OwnerMoveRefused("The write changed no record.\n" + "\n".join(faults))
    try:
        save_backup(keeper, rows, backup)
    except FileExistsError:
        raise OwnerMoveRefused(f"The write changed no record.\n{backup} exists. Name a new backup file.") from None
    owners = queued = 0
    for row in sorted(rows, key=lambda entry: int(entry.item_id[1:])):
        item = list_records.load(keeper, row.item_id)
        if item.owner != row.owner.id:
            item = the_list.update(keeper, row.item_id, {"owner": row.owner.id}, source=WRITE_SOURCE)
            owners += 1
        if row.state is list_records.ItemState.QUEUED and item.state in _QUEUE_FROM:
            _ = the_list.queue_item(keeper, row.item_id, top=False, source=WRITE_SOURCE)
            queued += 1
    kept = [row.kept for row in rows if row.kept]
    return (f"{len(rows)} rows read, {owners} owners changed, {queued} items queued, {len(kept)} states kept\n"
            + "".join(f"{line}\n" for line in kept))


class Arguments(argparse.Namespace):
    out: Path | None = None
    write: Path | None = None
    restore: Path | None = None
    backup: Path | None = None


@admitted
def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List 1103 owner move: write the lists, or apply corrected lists.")
    mode = parser.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("--out", type=Path, help="dry run: the folder for the lists; change no record")
    _ = mode.add_argument("--write", type=Path, help="the folder of corrected lists to apply; needs --backup")
    _ = mode.add_argument("--restore", type=Path, help="a backup file of a write: put its rows and queues back")
    _ = parser.add_argument("--backup", type=Path, help="with --write: a new file for the old owners, states and queues")
    args = parser.parse_args(arguments, namespace=Arguments())
    if (args.write is None) != (args.backup is None):
        parser.error("--backup goes with --write, and --write needs --backup")
    if args.restore is not None:
        result, refused = restore(args.restore)
        print(result, end="")
        return 1 if refused else 0
    members = staff.snapshot()
    if args.write is not None:
        try:
            keeper = record_store.list_keeper_row(conf.read_or_repository("console"), members)
        except ValueError as error:
            print(f"owner_move: {error}", file=sys.stderr)
            return 1
        try:
            print(write(keeper.id, args.write, members, cast(Path, args.backup)), end="")
        except OwnerMoveRefused as error:
            print(f"owner_move: {error}", file=sys.stderr)
            return 1
        return 0
    items = [row.item for row in list_records.scan_list_records(skip_unreadable=lambda _keeper, _identity: True)]
    print(dry_run(items, members, cast(Path, args.out)), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
