"""Write the staff ID in place of a producer name as the requester of old List records (List 3016).

Before List 3016, a record named its producer requester by name: `requested_by: "<name>"`.
The reader now takes only "nate", a staff ID or a filing session.
The code before List 3016 reads a staff ID too, so the repaired records work with both versions.

The List producer runs `--write` two times and sends both counts to the showrunner:
1. directly before the merge;
2. directly after the merge: the code before the merge writes names until the merge.

Until the second run, a record with a name stops each whole List read with "invalid requester".
The script changes only the header line and the log entries. It keeps each line ending.
A name that no single producer row holds stays, and the script names it and exits 1.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from scripts.list_stop.admission import admitted
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.production import list_records, record_store, staff, the_list
from scripts.production.development_roles import base_kind

_HEADER = re.compile(r'^(requested_by: )"([^"\r\n]+)"(\r?\n)$')
_FIELD = re.compile(r'("requested_by": )"([^"\r\n]+)"')
_FRONT = "---"
_LOG = "## Log"


def producer_ids(members: staff.StaffSnapshot) -> dict[str, staff.StaffId]:
    """Map each current and former producer name to its staff ID; leave out a name that two rows hold."""
    found: dict[str, set[staff.StaffId]] = {}
    for row in members.all_rows:
        if base_kind(row.kind) == "producer":
            for name in row.current_and_former_names:
                found.setdefault(name, set()).add(row.id)
    return {name: next(iter(ids)) for name, ids in found.items() if len(ids) == 1}


@dataclass
class Migration:
    """The repaired text, the count of changed values and the names that no single producer row holds."""
    text: str
    count: int = 0
    unmapped: set[str] = field(default_factory=set[str])


def _readable(value: str) -> bool:
    try:
        _ = list_records.read_requester(value)
    except list_records.ListError:
        return False
    return True


def _log_requester(line: str) -> str | None:
    """Give the requested_by field of a log entry line, or None."""
    if not line.startswith("- {"):
        return None
    try:
        entry = cast(object, json.loads(line[2:]))
    except ValueError:
        return None
    match entry:
        case {"action": "Added" | "Updated", "fields": {"requested_by": str(value)}}:
            return value
        case _:
            return None


def migrated(text: str, names: Mapping[str, staff.StaffId]) -> Migration:
    """Repair the front matter line and the log entries only; a text section keeps each character."""
    lines = record_store.lines_with_endings(text)
    result = Migration("")
    # The log is the last section, and a log entry holds no line break, so the last heading line starts it.
    log_start = max((index for index, line in enumerate(lines) if line.rstrip("\r\n") == _LOG), default=len(lines))
    in_front = False
    for index, line in enumerate(lines):
        bare = line.rstrip("\r\n")
        if index == 0 and bare == _FRONT:
            in_front = True
            continue
        if in_front:
            if bare == _FRONT:
                in_front = False
            elif (match := _HEADER.fullmatch(line)) is not None and not _readable(match.group(2)):
                lines[index] = _swap(match, names, result)
            continue
        if index > log_start and (value := _log_requester(bare)) is not None and not _readable(value):
            lines[index] = _FIELD.sub(lambda match: _swap(match, names, result) if match.group(2) == value else match.group(0),
                                      line, count=1)
    result.text = "".join(lines)
    return result


def _swap(match: re.Match[str], names: Mapping[str, staff.StaffId], result: Migration) -> str:
    name = match.group(2)
    if (staff_id := names.get(name)) is None:
        result.unmapped.add(name)
        return match.group(0)
    result.count += 1
    return match.group(0).replace(f'"{name}"', f'"{staff_id}"', 1)


@dataclass
class Repair:
    records: int = 0
    values: int = 0
    unmapped: dict[str, list[str]] = field(default_factory=dict[str, list[str]])


def repair(folder: Path, names: Mapping[str, staff.StaffId], *, write: bool) -> Repair:
    """Repair each record in the folder; give the counts and the names that stay, with their records."""
    outcome = Repair()
    for path in sorted(folder.glob("L*.md")):
        with path.open(encoding="utf-8", newline="") as stream:
            migration = migrated(stream.read(), names)
        for name in migration.unmapped:
            outcome.unmapped.setdefault(name, []).append(path.stem)
        if migration.count:
            outcome.records, outcome.values = outcome.records + 1, outcome.values + migration.count
            if write:
                write_bytes_atomic(path, migration.text.encode("utf-8"))
    return outcome


class Arguments(argparse.Namespace):
    write: bool = False


@admitted
def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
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
            outcome = repair(store.folder(), producer_ids(members), write=args.write)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"repair_list_requesters: {error}", file=sys.stderr)
        return 1
    print(f"{'Repaired' if args.write else 'Would repair'} {outcome.records} records ({outcome.values} requester values).")
    for name, records in sorted(outcome.unmapped.items()):
        print(f"repair_list_requesters: no single producer row holds the name {name!r}: {', '.join(records)}. "
              + "Repair these records by hand.", file=sys.stderr)
    return 1 if outcome.unmapped else 0


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], lambda _: main()))
