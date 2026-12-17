"""Write the staff ID in place of a producer name as the requester of old List records (List 3016).

Before List 3016, a record named its producer requester by name: `requested_by: "<name>"`.
The reader now takes only "nate", a staff ID or a filing session. Run this repair one time, before the merge.
The code before List 3016 reads a staff ID too, so the repaired records work with both versions.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from scripts.lib.atomic_file import write_text_atomic
from scripts.production import list_records, staff, the_list
from scripts.production.development_roles import base_kind

_HEADER = re.compile(r'^(requested_by: )"([^"\n]+)"$', re.MULTILINE)
_FIELD = re.compile(r'("requested_by": )"([^"\n]+)"')


def producer_ids(members: staff.StaffSnapshot) -> dict[str, staff.StaffId]:
    """Map each current and former producer name to its staff ID; leave out a name that two rows hold."""
    found: dict[str, set[staff.StaffId]] = {}
    for row in members.all_rows:
        if base_kind(row.kind) == "producer":
            for name in row.current_and_former_names:
                found.setdefault(name, set()).add(row.id)
    return {name: next(iter(ids)) for name, ids in found.items() if len(ids) == 1}


def migrated(text: str, names: Mapping[str, staff.StaffId]) -> tuple[str, int]:
    """Give the record text with staff IDs in place of producer names, and the count of changed values."""
    count = 0

    def swap(match: re.Match[str]) -> str:
        nonlocal count
        if (staff_id := names.get(match.group(2))) is None:
            return match.group(0)
        count += 1
        return f'{match.group(1)}"{staff_id}"'

    return _FIELD.sub(swap, _HEADER.sub(swap, text)), count


def repair(folder: Path, names: Mapping[str, staff.StaffId], *, write: bool) -> tuple[int, int]:
    """Repair each record in the folder; give the count of records and of values."""
    records = values = 0
    for path in sorted(folder.glob("L*.md")):
        text, count = migrated(path.read_text(encoding="utf-8"), names)
        if count:
            records, values = records + 1, values + count
            if write:
                write_text_atomic(path, text)
    return records, values


class Arguments(argparse.Namespace):
    write: bool = False


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--write", action="store_true", help="save the repaired records")
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        members = staff.snapshot()
        keeper = the_list.list_producer_row(members)
        caller = members.by_current_session(staff.caller_identity())
        if caller is None or caller.id != keeper.id:
            raise list_records.ListError("Only the List producer can run the requester repair.")
        store = list_records.item_store(keeper.id)
        with store.locked():
            records, values = repair(store.folder(), producer_ids(members), write=args.write)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"repair_list_requesters: {error}", file=sys.stderr)
        return 1
    print(f"{'Repaired' if args.write else 'Would repair'} {records} records ({values} requester values).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
