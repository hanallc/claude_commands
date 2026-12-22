"""Report open List items whose Unit field needs producer review."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from itertools import groupby

from scripts.production import list_records, staff
from scripts.production.development_roles import base_kind
from scripts.production.list_records import ItemOwner, ItemState, ListItem


class UnitMeaning(StrEnum):
    EMPTY = "empty"
    OWNER = "owner"
    OWN_PRODUCTION = "own production"
    OTHER_UNIT = "other unit"
    NOT_RESOLVED = "not resolved"


@dataclass(frozen=True)
class UnitMatch:
    meaning: UnitMeaning
    row: staff.StaffRow | staff.UnresolvedStaffName


@dataclass(frozen=True)
class OwnerReportEntry:
    number: int
    title: str
    producer: staff.StaffId
    owner: ItemOwner
    unit: str
    match: UnitMatch
    next_step: str


@dataclass(frozen=True)
class OwnerReport:
    counts: dict[UnitMeaning, int]
    entries: tuple[OwnerReportEntry, ...]


def resolve(value: str, owner: ItemOwner, record: staff.StaffSnapshot) -> UnitMatch:
    if not value:
        return UnitMatch(UnitMeaning.EMPTY, staff.UnresolvedStaffName.UNLISTED)

    row = record.by_id(staff.StaffId(value))
    if row is None:
        member = record.by_id(staff.StaffId(owner))
        if member is not None and member.name == value:
            return UnitMatch(UnitMeaning.OWNER, member)

        units = [unit for unit in record.rows if unit.name == value and base_kind(unit.kind) == "unit"]
        if not units:
            return UnitMatch(UnitMeaning.NOT_RESOLVED, staff.UnresolvedStaffName.UNLISTED)
        if len(units) > 1:
            units = [unit for unit in units if isinstance(unit.parent, staff.ReportsTo) and unit.parent.id == owner]
            if len(units) != 1:
                return UnitMatch(UnitMeaning.NOT_RESOLVED, staff.UnresolvedStaffName.AMBIGUOUS)
        row = units[0]

    if row.id == owner:
        return UnitMatch(UnitMeaning.OWNER, row)
    if base_kind(row.kind) == "unit" and isinstance(row.parent, staff.ReportsTo) and row.parent.id == owner:
        return UnitMatch(UnitMeaning.OWN_PRODUCTION, row)
    return UnitMatch(UnitMeaning.OTHER_UNIT, row)


def owner_report(items: Iterable[ListItem], record: staff.StaffSnapshot) -> OwnerReport:
    counts = {meaning: 0 for meaning in UnitMeaning}
    entries: list[OwnerReportEntry] = []
    for item in items:
        if item.state in (ItemState.DELIVERED, ItemState.CLOSED):
            continue
        match = resolve(item.unit, item.owner, record)
        counts[match.meaning] += 1
        if match.meaning in (UnitMeaning.EMPTY, UnitMeaning.OWNER):
            continue
        entries.append(OwnerReportEntry(
            item.number, item.title, item.producer, item.owner, item.unit, match, item.next_step,
        ))
    entries.sort(key=lambda entry: (entry.producer, entry.number))
    return OwnerReport(counts, tuple(entries))


def main() -> None:
    record = staff.snapshot()
    report = owner_report((row.item for row in list_records.scan_list_records()), record)
    for meaning, count in report.counts.items():
        print(f"{meaning}: {count}")
    for producer, entries in groupby(report.entries, key=lambda entry: entry.producer):
        print(f"\n{record.page_name(producer)}")
        for entry in entries:
            row = entry.match.row
            meaning = entry.match.meaning.value
            if isinstance(row, staff.StaffRow):
                meaning = f"{meaning}, {record.qualified_name(row)}"
            print(f"  {entry.number} {entry.title}")
            print(f"    Owner: {record.page_name(entry.owner)}")
            print(f"    Unit: {entry.unit} ({meaning})")
            print(f"    Next step: {entry.next_step}")


if __name__ == "__main__":
    main()
