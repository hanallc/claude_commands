#!/usr/bin/env python3
"""List the work for the cull, check the decisions, or group New items by owner."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import html
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

from scripts.lib import git_files
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import shown_time
from scripts.production import list_records, staff, the_list
from scripts.production.list_records import ItemState, ItemType, ListItem, RequestedBy
from scripts.review_links.list_page import owner_name


GROUPS = ("Proposals", "Efficiency", "Next")
HEADER = "| Source | Title | Requester | Owner | Age in days | Answer | Reason |"
RULE = "| --- | --- | --- | --- | ---: | --- | --- |"
# An editor can align the columns.
TABLE = re.compile(r"\s*\|\s*".join(map(re.escape, HEADER.strip("| ").split(" | "))) + r"\s*\|\s*\n[|: -]+$", re.MULTILINE)
# These moves saved nate as the requester of each Proposal.
MOVE_SOURCES = ("moved from Review", "efficiency ledger")
REQUESTER_NOT_KNOWN = "requester not known"


class CullRow(NamedTuple):
    source: str
    title: str
    requester: str
    owner: str
    days: str


def cell(text: str) -> str:
    return html.escape(" ".join(text.splitlines()), quote=False).replace("|", "&#124;")


def age(now: datetime, opened: list_records.Timestamp) -> str:
    if not isinstance(opened, datetime):
        return "Unknown"
    return str(max(0, (now - opened.astimezone(UTC)).days))


def requester(item: ListItem, members: staff.StaffSnapshot) -> str:
    if item.requested_by is not RequestedBy.NATE:
        return owner_name(members, staff.StaffId(item.requested_by))
    return REQUESTER_NOT_KNOWN if item.log and item.log[0].source in MOVE_SOURCES else "nate"


def read_quotes(path: Path) -> dict[str, str]:
    """Read item numbers, each with words of its original record."""
    quotes: dict[str, str] = {}
    for line in filter(str.strip, path.read_text(encoding="utf-8").splitlines()):
        identity, _, quote = line.partition(" ")
        if not re.fullmatch(r"L\d+", identity) or not quote.strip():
            raise ValueError(f"{path}: expected an item number and the words of the record: {line}")
        quotes[identity] = quote.strip()
    return quotes


def line_dates(path: Path, lines: list[str]) -> list[datetime]:
    try:
        _ = git_files.locate(path.parent)
    except git_files.NotACheckout:
        return [datetime.fromtimestamp(path.stat().st_mtime, UTC)] * len(lines)
    result = subprocess.run(["git", "blame", "--line-porcelain", "--", path.name],
                            cwd=path.parent, capture_output=True)
    if result.returncode:
        raise OSError(f"{path}: {result.stderr.decode(errors='replace').strip()}")
    dates: list[datetime] = []
    content: list[str] = []
    for line in result.stdout.split(b"\n"):
        if line.startswith(b"author-time "):
            dates.append(datetime.fromtimestamp(int(line.split()[1]), UTC))
        elif line.startswith(b"\t"):
            content.append(line[1:].removesuffix(b"\r").decode())
    if content != lines[:len(content)] or any(lines[len(content):]):
        raise ValueError(f"{path}: Git and the file disagree. Read the file again.")
    return dates


def next_rows(folders: Sequence[Path], now: datetime) -> list[CullRow]:
    rows: list[CullRow] = []
    for folder in dict.fromkeys(path.expanduser().resolve() for path in folders):
        for path in sorted(folder.iterdir()):
            if not path.name.endswith("-next.md"):
                continue
            lines = path.read_text(encoding="utf-8").split("\n")
            opened = [i for i, line in enumerate(lines) if line.startswith("- [ ]")]
            if not opened:
                continue
            dates = line_dates(path, lines)
            owner = cell(path.name.removesuffix("-next.md"))
            for i in opened:
                source = cell(f"{path}:{i + 1}")
                rows.append(CullRow(source, cell(lines[i][5:].strip()), REQUESTER_NOT_KNOWN, owner, age(now, dates[i])))
    return rows


def cull(items: Iterable[ListItem], members: staff.StaffSnapshot, now: datetime, folders: Sequence[Path],
         asked: Mapping[str, str], words: Mapping[str, str]) -> str:
    proposals: list[CullRow] = []
    efficiency: list[CullRow] = []
    proofs: list[str] = []
    both = requested = tagged = 0
    for item in items:
        if item.state is ItemState.CLOSED:
            continue
        proposal = list_records.item_type(item) is ItemType.PROPOSAL
        efficient = any(tag.text == "efficiency" for tag in item.tags)
        if not (proposal or efficient):
            continue
        tagged += int(efficient)
        both += int(proposal and efficient)
        who = requester(item, members)
        if proposal and (who == "nate" or item.id in asked):
            requested += 1
            if who != "nate":
                proofs.append(f"- {item.id}, {cell(item.title)}: {cell(asked[item.id])}")
            continue
        if item.id in words:
            who = f"{who}. Words of nate: {words[item.id]}"
        group = proposals if proposal else efficiency
        owner = cell(owner_name(members, item.owner))
        group.append(CullRow(item.id, cell(item.title), cell(who), owner, age(now, item.opened)))
    plans = next_rows(folders, now)
    lines = ["# Cull report", "", shown_time(now, labeled=True), "",
             f"- Open Proposals — Dec 5: 216. Now: {len(proposals) + requested}.",
             f"- Open items with the efficiency tag — Dec 5: 165. Now: {tagged}.",
             f"- Open -next lines — Dec 5: 108. Now: {len(plans)}.",
             f"- Items in both groups: {both}.",
             f"- Proposals that nate requested and the cull excludes: {requested}.", "",
             "Enter `keep as a Proposal` or `close` and a reason for each row.", ""]
    if proofs:
        lines.extend(("The original record shows that nate asked for these Proposals:", "", *proofs, ""))
    groups = dict(zip(GROUPS, (proposals, efficiency, plans), strict=True))
    for name, rows in groups.items():
        lines.append(f"- {name} rows: {len(rows)}")
    for name, rows in groups.items():
        # Keep the source names so check can identify a deleted row without a second List scan.
        lines.extend(("", f"## {name}", "", f"<!-- Sources: {' | '.join(row.source for row in rows)} -->", "", HEADER, RULE))
        lines.extend(f"| {' | '.join(row)} |  |  |" for row in rows)
    return "\n".join(lines) + "\n"


def check(report: str) -> int:
    errors: list[str] = []
    sections = report.split("\n## ")
    head = sections[0]
    if len(sections) != len(GROUPS) + 1:
        raise ValueError("Expected the Proposals, Efficiency and Next tables.")
    for name, section in zip(GROUPS, sections[1:], strict=True):
        count = re.search(rf"^- {name} rows: (\d+)$", head, re.MULTILINE)
        sources = re.search(r"^<!-- Sources: (.*) -->$", section, re.MULTILINE)
        header = TABLE.search(section)
        if not count or not sources or not header or not section.startswith(name + "\n"):
            errors.append(f"{name}: missing count, source list or table.")
            continue
        expected = Counter(sources[1].split(" | ") if sources[1] else [])
        rows = [line.strip() for line in section[header.end():].splitlines() if line.strip()]
        if len(rows) != int(count[1]):
            errors.append(f"{name}: expected {count[1]} rows. Found {len(rows)}.")
        for row in rows:
            cells = [part.strip() for part in re.split(r"(?<!\\)\|", row)]
            if len(cells) != 9 or cells[0] or cells[-1]:
                errors.append(f"{name}: invalid row {row}")
                continue
            source, answer, reason = cells[1], cells[6], cells[7]
            expected[source] -= 1
            if answer not in ("keep as a Proposal", "close"):
                errors.append(f"{source}: invalid answer." if answer else f"{source}: missing answer.")
            if not reason:
                errors.append(f"{source}: missing reason.")
        for source, missing in expected.items():
            if missing:
                errors.append(f"{name}: {'missing' if missing > 0 else 'unexpected'} row {source}.")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


def new_items(items: Iterable[ListItem], members: staff.StaffSnapshot, now: datetime) -> str:
    groups: dict[tuple[str, str], list[str]] = {}
    for item in items:
        if item.state is not ItemState.NEW or list_records.is_question_type(item):
            continue
        owner = cell(owner_name(members, item.owner))
        kind = list_records.item_type(item).value
        groups.setdefault((owner, str(item.owner)), []).append(
            f"| {item.id} | {cell(item.title)} | {kind} | {owner} | {age(now, item.opened)} |")
    total = sum(map(len, groups.values()))
    lines = ["# New items for nate", "", shown_time(now, labeled=True), "", f"Total: {total}"]
    for (owner, _), rows in sorted(groups.items()):
        lines.extend(("", f"## {owner} ({len(rows)})", "", "| Number | Title | Type | Owner | Age in days |",
                      "| --- | --- | --- | --- | ---: |", *rows))
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("cull")
    _ = report.add_argument("--next", type=Path, action="append", required=True)
    _ = report.add_argument("--asked", type=Path, help="one item number and the words of its original record on each line")
    _ = report.add_argument("--words", type=Path, help="one item number and the words of nate for its row on each line")
    for command in (report, commands.add_parser("new")):
        _ = command.add_argument("--out", type=Path, required=True)
    _ = commands.add_parser("check").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    verb = cast(str, args.command)
    try:
        if verb == "check":
            return check(cast(Path, args.file).read_text(encoding="utf-8"))
        records = list_records.scan_list_records(require_root=True, skip_recursive_rows=False)
        items = sorted((row.item for row in records), key=lambda item: item.number)
        members, now = staff.snapshot(), the_list.now()
        if members.completeness is staff.StaffCompleteness.INCOMPLETE:
            raise ValueError("The staff record is not complete.")
        if verb == "cull":
            asked, words = (read_quotes(path) if path else {} for path in cast(tuple[Path | None, ...], (args.asked, args.words)))
            text = cull(items, members, now, cast(list[Path], args.next), asked, words)
        else:
            text = new_items(items, members, now)
        write_text_atomic(cast(Path, args.out), text)
        return 0
    except (OSError, ValueError) as error:
        print(f"cull_report: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
