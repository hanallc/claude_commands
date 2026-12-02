"""List 1103 Phase 3: give each showrunner-owned open item its real owner.

The dry run writes one list for each showrunner and one list of producer fields that disagree with the
producer map. It changes no record. Each showrunner corrects its list; the write reads the corrected lists.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.production import investigation, producer_map, staff, the_list

# The kinds that the unit field can name. A unit of the item's own showrunner wins over a unit of the same name elsewhere.
_OWNER_KINDS: tuple[staff.Kind, ...] = ("unit", "showrunner")
PRODUCERS_FILE = "producers.md"


@dataclass(frozen=True)
class OwnerProposal:
    """One showrunner-owned open item, its proposed owner and state, and why the unit field gave no owner."""

    item: the_list.ListItem
    showrunner: staff.StaffRow
    owner: staff.StaffRow
    state: the_list.ItemState
    note: str


@dataclass(frozen=True)
class ProducerMismatch:
    """An open item whose producer field is not the producer that the map gives for its owner."""

    item: the_list.ListItem
    owner: staff.StaffRow
    mapped: str


MapLookup = Callable[[staff.StaffId, staff.StaffSnapshot], producer_map.MappedProducer | producer_map.NoProducer]


def unit_owner(item: the_list.ListItem, showrunner: staff.StaffRow,
               members: staff.StaffSnapshot) -> staff.StaffRow | str:
    """The member the unit field names, or the reason it names none."""
    text = item.unit.strip().rstrip(".").strip()
    rows = [row for kind in _OWNER_KINDS for row in staff.active(members, kind) if row.name.casefold() == text.casefold()]
    own = [row for row in rows if showrunner.id in investigation.owner_chain(row.id, members)]
    match = own or rows
    if len(match) == 1:
        return match[0]
    return f"unit field '{item.unit}' names {'more than one member' if match else 'no active unit'}"


def proposed_state(item: the_list.ListItem, owner: staff.StaffRow, showrunner: staff.StaffRow) -> the_list.ItemState:
    """Working stays Working. A New item with a new owner goes to Queued. Other states wait for the marks phase."""
    if item.state is the_list.ItemState.NEW and owner != showrunner:
        return the_list.ItemState.QUEUED
    return item.state


def owner_proposals(items: Iterable[the_list.ListItem], members: staff.StaffSnapshot) -> tuple[OwnerProposal, ...]:
    """Propose an owner for each open item that a showrunner owns: the unit field, else the showrunner."""
    proposals: list[OwnerProposal] = []
    for item in sorted(items, key=lambda row: row.number):
        if item.state is the_list.ItemState.CLOSED or isinstance(item.owner, the_list.UnassignedOwner):
            continue
        showrunner = members.by_id(item.owner)
        if showrunner is None or showrunner.kind != "showrunner":
            continue
        found = unit_owner(item, showrunner, members) if item.unit.strip() else showrunner
        owner, note = (found, "") if isinstance(found, staff.StaffRow) else (showrunner, found)
        proposals.append(OwnerProposal(item, showrunner, owner, proposed_state(item, owner, showrunner), note))
    return tuple(proposals)


def producer_mismatches(items: Iterable[the_list.ListItem], proposals: Sequence[OwnerProposal],
                        members: staff.StaffSnapshot,
                        lookup: MapLookup = producer_map.producer_for) -> tuple[ProducerMismatch, ...]:
    """List each open item whose producer field disagrees with the map of its owner after the move."""
    moved = {proposal.item.id: proposal.owner for proposal in proposals}
    mismatches: list[ProducerMismatch] = []
    for item in sorted(items, key=lambda row: row.number):
        if item.state is the_list.ItemState.CLOSED or isinstance(item.owner, the_list.UnassignedOwner):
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


def showrunner_list(showrunner: staff.StaffRow, proposals: Sequence[OwnerProposal]) -> str:
    """One showrunner's list. The showrunner changes the Owner or State cell of a row, and nothing else."""
    lines = [f"# Owner move: {showrunner.name}", "",
             f"Dry run: {len(proposals)} open items. No record changed.",
             "Change the Owner cell to a unit, to this showrunner or to a producer, by name.",
             "Change the State cell to New, Queued or Working. The write keeps the old item order.", "",
             "| Item | Owner | State | Now | Title | Note |", "| --- | --- | --- | --- | --- | --- |"]
    lines.extend(_row(row.item.id, row.owner.name, row.state.value, row.item.state.value, row.item.title, row.note)
                 for row in proposals)
    return "\n".join(lines) + "\n"


def producers_list(mismatches: Sequence[ProducerMismatch], members: staff.StaffSnapshot) -> str:
    """The open items whose producer field disagrees with the producer map. morty settles each one."""
    lines = ["# Producer field and producer map", "",
             f"Dry run: {len(mismatches)} open items. The owner is the owner after the move. No record changed.", "",
             "| Item | Owner | Producer field | Map | Title |", "| --- | --- | --- | --- | --- |"]
    lines.extend(_row(row.item.id, row.owner.name, members.page_name(row.item.producer), row.mapped, row.item.title)
                 for row in mismatches)
    return "\n".join(lines) + "\n"


def dry_run(items: Sequence[the_list.ListItem], members: staff.StaffSnapshot, folder: Path,
            lookup: MapLookup = producer_map.producer_for) -> str:
    """Write each showrunner's list and the producer list into the folder. Return a count line for each."""
    proposals = owner_proposals(items, members)
    folder.mkdir(parents=True, exist_ok=True)
    summary: list[str] = []
    for showrunner in sorted({row.showrunner for row in proposals}, key=lambda row: row.name):
        own = [row for row in proposals if row.showrunner == showrunner]
        _ = (folder / f"{showrunner.name}.md").write_text(showrunner_list(showrunner, own), encoding="utf-8")
        moved = sum(row.owner != showrunner for row in own)
        notes = sum(bool(row.note) for row in own)
        summary.append(f"{showrunner.name}: {len(own)} items, {moved} to another owner, {notes} with a note")
    mismatches = producer_mismatches(items, proposals, members, lookup)
    _ = (folder / PRODUCERS_FILE).write_text(producers_list(mismatches, members), encoding="utf-8")
    summary.append(f"producer field and map disagree: {len(mismatches)} items")
    return "\n".join(summary) + "\n"


class Arguments(argparse.Namespace):
    out: Path = Path()


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List 1103 owner move: dry run. Write the lists; change no record.")
    _ = parser.add_argument("--out", type=Path, required=True, help="the folder for the lists")
    args = parser.parse_args(arguments, namespace=Arguments())
    items = [row.item for row in the_list.scan_list_records(skip_unreadable=lambda _keeper, _identity: True)]
    print(dry_run(items, staff.snapshot(), args.out), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
