"""Repair the source and answer time of owner moves. Use --write to save the changes."""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import replace
from pathlib import Path

from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.user_zone import user_zone
from scripts.list_stop.admission import admitted
from scripts.production import list_records, record_store, staff, the_list

_ANSWER = re.compile(r'(nate answered the check of the plan of .+?) at (\d{4}-\d\d-\d\dT\S+): (".*")')


def repair_log(lines: list[str], number: int) -> None:
    start = max((i for i, line in enumerate(lines) if line.rstrip("\r\n") == "## Log"), default=len(lines))
    first: dict[tuple[str, str], tuple[int, list_records.ItemChange]] = {}
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if not line.startswith("- {") or ("owner-move-plan-" not in line and "nate answered the check" not in line):
            continue
        entry = list_records.read_log_line(line, number, lambda raw: list_records.decode_schedule(raw, list_records.series_run_limit))
        content = entry.what
        if (entry.source == list_records.PAGE_SOURCE and isinstance(content, list_records.PageFeedback)
                and content.request.startswith("owner-move-plan-")):
            position, entry = first.setdefault((content.request, content.words), (index, entry))
            notice = replace(content, origin=list_records.PageNoticeOrigin.OWNER_MOVE, form_words="", carries_action_words=False)
            if position != index:
                lines[index] = ""
            change = replace(entry, what=notice, source=list_records.OWNER_MOVE_SOURCE)
        elif (entry.source == list_records.OWNER_MOVE_SOURCE and isinstance(content, str)
              and (answer := _ANSWER.fullmatch(content))):
            position = index
            moment = list_records.required_time(answer[2])
            change = replace(entry, what=f"{answer[1]} on {list_records.short_list_time(moment, user_zone())}: {answer[3]}")
        else:
            continue
        previous = lines[position]
        ending = previous[len(previous.rstrip("\r\n")):]
        lines[position] = the_list.moved_log_lines((change,)) + ending


def repair(folder: Path, *, write: bool) -> None:
    count = 0
    for path in sorted(folder.glob("L*.md")):
        if not path.stem[1:].isdigit():
            continue
        before = record_store.lines_with_endings(path.read_bytes().decode("utf-8"))
        after = before.copy()
        repair_log(after, int(path.stem[1:]))
        if before == after:
            continue
        print(path.stem)
        for old, new in zip(before, after, strict=True):
            if old != new:
                print("Before", old.rstrip("\r\n"))
                print("After", new.rstrip("\r\n") or "(removed)")
        if write:
            write_bytes_atomic(path, "".join(after).encode("utf-8"))
        count += 1
    if count == 0:
        print("No records need repair.")


class Arguments(argparse.Namespace):
    write: bool = False


@admitted
def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--write", action="store_true", help="save the repaired records")
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        members = staff.snapshot()
        keeper = the_list.list_producer_row(members)
        caller = members.by_current_session(staff.caller_identity())
        if caller is None or caller.id != keeper.id:
            raise list_records.ListError("Only the List producer can repair the owner move history.")
        store = list_records.item_store(keeper.id)
        with store.locked():
            repair(store.folder(), write=args.write)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"repair_move_history: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], lambda _: main()))
