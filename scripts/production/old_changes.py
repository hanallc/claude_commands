"""List 2929: put old changes on old finished items, as closed rows that ask nothing of nate.

Each Delivered or Closed item with no change row gets its changes. A merge on main before Dec 4 that names the
item gets one row: its Change-Review words, else its commit subject; the check falls back to the item's Done when
line. An item with no such merge gets one row for the whole item: its Done when line, with NO_CHECK. Every
row goes straight to Reviewed with OLD_VERDICT, so it raises no count, no push and no Needs me mark (rule 4).
Without --write the run writes copies of the lists and reports the rows (the rehearsal).
A whole-item row of an item finished from Dec 16 on goes to To review as a normal change of its finish time,
because OLD_VERDICT says "before Dec 16" (List 2929).
Run merge_records.py add-entries first. An item whose merges are all from Dec 4 on and that still has no row gets
a whole-item row: add-entries ties a merge to an item only by its item line, and a hana merge names its item only
in its subject.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from scripts.list_stop.admission import admitted
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.production import (
    change_reasons, change_review, item_refs, list_destination, list_records, list_settings, producer_names, staff, the_list,
)
from scripts.review_links import review_events

OLD_VERDICT = "before Dec 16, no check"
NO_CHECK = "No check steps were recorded for this old change."
WHOLE_ITEM = "whole item"
BEFORE = "2026-12-04"
# OLD_VERDICT says "before Dec 16": a whole-item row of an item finished from this day on is a normal change.
CHECKED_FROM = date(2026, 12, 16)
KEEPER = staff.StaffId("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a")
_TRAILER = re.compile(r"^Change-Review-Item:\s*L?(\d+)\s*$", re.MULTILINE)
# A "Join <branch> into <branch>" subject is a merge subject too (change rows C131 and C303).
_MERGE = re.compile(r"^(Merge\b|merge(\([^)]*\))?:|Join\b.*\binto\b)")
_PREFIX = re.compile(r"^[A-Za-z]+(\([^)]*\))?!?:\s*")
_REFERENCE = re.compile(r"\s*\((?:List\s+|L)\d+[^)]*\)|\bL\d+(?:/\S+)?\s*[—–-]\s*|\bList\s+\d+:?\s*|\bL\d+(?:/\S+)?\b:?\s*")
# Closing words that are a note about the close, not a result (rule b). A producer name also starts a note (close_note).
_CLOSE_NOTE = re.compile(r"^(delete|remove|closed|nate|the efficiency ledger|done\b|you |read by|removed|question closed)"
                         + r"|\b(tracking|retire|on the Studio)\b", re.IGNORECASE)
_FIRST_WORD = re.compile(r"[\w-]+")
# "item N" alone also names other numbers, such as a Hanadocs backlog item, so only "List item N" counts.
_NAMED = re.compile(r"\bList\s+(\d+)\b|\(L(\d+)\)|\bL(\d+)\b|\bList\s+item\s+(\d+)\b")


@dataclass(frozen=True)
class OldChange:
    """One row to add. merge is empty for a whole-item row.

    finished is the finish time of a whole-item row from CHECKED_FROM on: that row goes to To review, not closed.
    producer is the item's producer, who owns such a row.
    """
    item: str
    merge: str
    change: str
    check: str
    owner: str
    finished: datetime | None = None
    producer: str = ""


def named_items(subject: str, body: str) -> set[str]:
    """The items a message names. A message that names several items keeps only its trailer and subject items."""
    found = {next(group for group in match.groups() if group) for match in _NAMED.finditer(subject + "\n" + body)}
    trailer = set(_TRAILER.findall(body))
    if len(found | trailer) <= 1:
        return found | trailer
    return trailer | {next(group for group in match.groups() if group) for match in _NAMED.finditer(subject)}


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True,
                          check=True).stdout


@dataclass(frozen=True)
class MergeText:
    """What one merge did for one item: before is True when it is before BEFORE."""
    before: bool
    change: str
    check: str


def _text(item: str, subject: str, body: str) -> tuple[str, str, bool]:
    """The change and check words of one message for one item, and whether they come from a Change-Review line."""
    for entry in item_refs.entries(body):
        named = entry.work_item if isinstance(entry, item_refs.Visible) else None
        if isinstance(entry, item_refs.Visible) and (not isinstance(named, item_refs.WorkListItem)
                                                     or named.identity.removeprefix("L") == item):
            return _words(entry.change), _words(entry.how()), True
    # A merge subject says where work went, not what changed: the row takes the item's words (rule c).
    return ("" if _MERGE.match(subject) else plain_subject(subject)), "", False


def plain_subject(subject: str) -> str:
    """A commit subject without its type prefix and item references, starting with a capital (rule a)."""
    text = _words(_REFERENCE.sub("", _PREFIX.sub("", subject, count=1))).strip(" -—:;,")
    return text[:1].upper() + text[1:]


def merge_items(repository: Path, branch: str = "origin/main") -> dict[str, dict[str, MergeText]]:
    """Each item, and each first-parent commit of main that names it, with the words of its change.

    A commit names an item in its own message or in the messages of the commits it merges. The change words
    come from a Change-Review line that names the item, else from the subject of a merged commit, else from
    the subject of the commit itself.
    """
    found: dict[str, dict[str, MergeText]] = {}
    log = _git(repository, "log", "--first-parent", "--format=%H%x00%P%x00%cI%x00%s%x00%b%x01", branch)
    for record in filter(None, (chunk.strip("\n") for chunk in log.split("\x01"))):
        sha, parents, when, subject, body = record.split("\x00", 4)
        messages: list[tuple[str, str]] = []
        if len(merged := parents.split()) == 2:
            inner = _git(repository, "log", "--format=%s%x00%b%x01", f"{merged[0]}..{merged[1]}")
            for message in filter(None, (chunk.strip("\n") for chunk in inner.split("\x01"))):
                inner_subject, _, inner_body = message.partition("\x00")
                messages.append((inner_subject, inner_body))
        messages.append((subject, body))
        texts: dict[str, tuple[str, str, bool]] = {}
        for message_subject, message_body in messages:
            for item in named_items(message_subject, message_body):
                text = _text(item, message_subject, message_body)
                # A Change-Review line wins over a subject, and a subject wins over a merge subject.
                if item not in texts or (text[2], bool(text[0])) > (texts[item][2], bool(texts[item][0])):
                    texts[item] = text
        for item, (change, check, _) in texts.items():
            found.setdefault(item, {})[sha] = MergeText(when[:10] < BEFORE, change, check)
    return found


def _words(text: str) -> str:
    return " ".join(text.split())


def close_note(closing: str, producers: frozenset[str]) -> bool:
    """True when closing words are a note about the close: a fixed note start, or a producer name first."""
    first = _FIRST_WORD.match(closing)
    return bool(_CLOSE_NOTE.search(closing) or (first and first.group().casefold() in producers))


def whole_item_change(item: list_records.ListItem, producers: frozenset[str]) -> str:
    """What an item changed: its Done when line, else closing words that state a result, else its title (rule b)."""
    if done := _words(item.done_when):
        return done
    if (closing := _words(item.closing_words)) and not close_note(closing, producers):
        return closing
    title = _words(item.title)
    if change_reasons.kind(item) == "Bug":
        return "Repaired: " + re.sub(r"^Bug:\s*", "", title)
    return "Done: " + title


def _rows(paths: Sequence[Path]) -> list[tuple[str, dict[str, str]]]:
    """Each row of each list that is not withdrawn, with the name of its list."""
    return [(change_review._owner(path), row) for path in paths  # pyright: ignore[reportPrivateUsage]
            for row in change_review.review_rows(path)
            if not change_review._withdrawn(row)]  # pyright: ignore[reportPrivateUsage]


def _item(row: Mapping[str, str]) -> str:
    return change_review._plain(row.get(change_review.ITEM, "")).strip().removeprefix("L")  # pyright: ignore[reportPrivateUsage]


def producer_lists(items: Sequence[list_records.ListItem], rows: Sequence[tuple[str, dict[str, str]]]) -> dict[str, str]:
    """Each producer and the list that holds the most rows of its items."""
    producer = {str(item.number): str(item.producer) for item in items}
    counts: dict[str, Counter[str]] = {}
    for owner, row in rows:
        if (found := producer.get(_item(row))) is not None:
            counts.setdefault(found, Counter())[owner] += 1
    return {found: count.most_common(1)[0][0] for found, count in counts.items()}


@dataclass(frozen=True)
class ListNames:
    """The list that takes the merges of each repository, and the list for an item whose producer has none.

    The run gets the names from its options: a list name is a showrunner name, and code stores none.
    """
    repositories: Mapping[Path, str]
    default: str


@dataclass(frozen=True)
class Plan:
    rows: list[OldChange]
    skipped: Counter[str]


def _merge_row(item: list_records.ListItem, sha: str, text: MergeText, owner: str, producers: frozenset[str]) -> OldChange:
    """A merge row. A check with the same words as the change says NO_CHECK (List 2929 rule 1)."""
    change = text.change or whole_item_change(item, producers)
    check = text.check or _words(item.done_when)
    return OldChange(str(item.number), sha, change, NO_CHECK if not check or check == change else check, owner)


def planned(paths: Sequence[Path], names: ListNames, *, every_item: bool = False) -> Plan:
    """The rows to add, and the count of finished items that get none, by reason.

    every_item gives a whole-item row also to the items that no_work names (nate decides, List 2929).
    """
    items = the_list.records(KEEPER, include_closed=True, tolerate_read_errors=True)
    finished = sorted((item for item in items
                       if item.state in (list_records.ItemState.DELIVERED, list_records.ItemState.CLOSED)),
                      key=lambda item: item.number)
    existing = _rows(paths)
    linked = {_item(row) for _, row in existing}
    lists = producer_lists(items, existing)
    producers = producer_names.producer_names(staff.snapshot())
    merges: dict[str, dict[str, tuple[MergeText, str]]] = {}
    for repository, owner in names.repositories.items():
        for item, found in merge_items(repository).items():
            merges.setdefault(item, {}).update((sha, (text, owner)) for sha, text in found.items() if text.before)
    rows: list[OldChange] = []
    skipped: Counter[str] = Counter()
    for item in finished:
        number = str(item.number)
        if number in linked:
            skipped["has a change row"] += 1
        elif found := merges.get(number):
            rows.extend(_merge_row(item, sha, text, owner, producers) for sha, (text, owner) in sorted(found.items()))
        elif not every_item and (reason := change_reasons.no_work(item)):
            skipped[f"no change: {reason}"] += 1
        else:
            rows.append(_whole_item_row(item, lists.get(str(item.producer), names.default), producers))
    return Plan(rows, skipped)


def finished_at(item: list_records.ListItem) -> datetime | None:
    """The time of the last log change that gave the item its present finished state."""
    times = [change.time for change in item.log
             if isinstance(change.what, list_records.FieldChange)
             and (change.what.fields.get("state") is item.state
                  or (item.state is list_records.ItemState.CLOSED and change.what.action == "Closed"))]
    if times:
        return max(times)
    return item.updated if isinstance(item.updated, datetime) else None


def _whole_item_row(item: list_records.ListItem, owner: str, producers: frozenset[str]) -> OldChange:
    """A whole-item row. An item finished from CHECKED_FROM on gets a normal row with its finish time."""
    change = whole_item_change(item, producers)
    finished = finished_at(item)
    if finished is None or finished.astimezone(user_zone()) < datetime.combine(CHECKED_FROM, time(), user_zone()):
        return OldChange(str(item.number), "", change, NO_CHECK, owner)
    check = _words(item.done_when)
    return OldChange(str(item.number), "", change, NO_CHECK if not check or check == change else check, owner,
                     finished.astimezone(user_zone()), str(item.producer))


def _cells(row: OldChange, number: int) -> dict[str, str]:
    cell = change_review._cell  # pyright: ignore[reportPrivateUsage]
    return {"#": f"C{number}", "Change": cell(row.change), "Merged": row.merge[:change_review.SHORT] or WHOLE_ITEM,
            change_review.CHECK: cell(row.check), change_review.ITEM: f"L{row.item}"}


def write_rows(path: Path, rows: Sequence[OldChange], production: Path, day: date,
               rehearsal: change_review.ListRehearsal | None = None) -> list[dict[str, str]]:
    """Add each row in one list edit. Return the cells of each row.

    A row with no finish time goes straight to Reviewed with OLD_VERDICT. A row with one goes to To review.
    """
    if list_settings.is_moved(list_settings.Family.CHANGES):
        return []
    written: list[dict[str, str]] = []

    def write(lines: list[str]) -> bool:
        written.clear()
        number = change_review.next_number("".join(lines))
        for offset, row in enumerate(rows):
            cells = _cells(row, number + offset)
            if row.finished is not None:
                _add_to_review(path, lines, cells, row)
                written.append(cells)
                continue
            # The backfill entry makes the verdict read as closed, not as nate's "not works".
            change_review.append_row_review_log(cells, review_events.ReviewLog(
                datetime.now(user_zone()), change_review.BACKFILL_CLOSER, f"closed: {OLD_VERDICT}"))
            change_review._move_to_reviewed(path, lines, dict(cells), OLD_VERDICT, day)  # pyright: ignore[reportPrivateUsage]
            written.append(cells)
        return bool(rows)

    if rehearsal is not None:
        # The rehearsal edits its copy of the list and commits nothing (change_review.append_rows does the same).
        copy = rehearsal.copy(path)
        lines = change_review.read(copy).splitlines(keepends=True)
        if write(lines):
            write_text_atomic(copy, "".join(lines))
        return written
    _ = change_review._edit(path, production, day, write, lambda _: "List 2929 old changes")  # pyright: ignore[reportPrivateUsage]
    return written


def _add_to_review(path: Path, lines: list[str], cells: dict[str, str], row: OldChange) -> None:
    """Add a normal To review row: its finish time as the merge time, owned by the item's producer."""
    assert row.finished is not None
    cells["Merged"] = f"{row.finished:%Y-%m-%d %H:%M} · {WHOLE_ITEM}"
    cells[change_review.PRODUCER] = row.producer
    cells[change_review.PRODUCTION] = row.producer
    for column in (change_review.PRODUCTION, change_review.PRODUCER, change_review.ITEM):
        change_review._add_column(path, lines, change_review.SECTION, column)  # pyright: ignore[reportPrivateUsage]
    columns, _, end = change_review._table(path, lines, change_review.SECTION)  # pyright: ignore[reportPrivateUsage]
    change_review._insert(lines, end, [change_review._row(  # pyright: ignore[reportPrivateUsage]
        path, columns, {**dict.fromkeys(columns, ""), **cells})])


def link_rows(owner: str, written: Sequence[Mapping[str, str]]) -> int:
    """Put each written row on its List item, as a new change row is. Return the links made."""
    if list_settings.is_moved(list_settings.Family.CHANGES):
        return 0
    records = the_list.change_item_records()
    linked = 0
    for cells in written:
        key = f"{owner}/{cells['#']}"
        record = records.get(cells[change_review.ITEM])
        if record is None or key in record.item.reviews:
            continue
        the_list.link_published_change(list_destination.ListDestination(record.keeper, record.item.number), key)
        linked += 1
    return linked


def run(production: Path, names: ListNames, *, write: bool, examples: int, every_item: bool = False) -> list[str]:
    """Plan and write the rows (or rehearse them). Return the report lines."""
    if list_settings.is_moved(list_settings.Family.CHANGES):
        return ["The List items already hold the finished work. There are no changes to add."]
    folder = change_review.lists_directory()
    paths = sorted(folder.glob(change_review.PREFIX + "*.md"))
    plan = planned(paths, names, every_item=every_item)
    day = change_review.today()
    by_list: dict[str, list[OldChange]] = {}
    for row in plan.rows:
        by_list.setdefault(row.owner, []).append(row)
    items = len({row.item for row in plan.rows})
    whole = sum(1 for row in plan.rows if not row.merge)
    report = [f"{'written' if write else 'rehearsal'}: {len(plan.rows)} rows on {items} items ({whole} whole-item rows)"]
    report.extend(f"skipped {count}: {reason}" for reason, count in plan.skipped.most_common())
    shown: list[str] = []
    with tempfile.TemporaryDirectory() as scratch:
        rehearsal = None if write else change_review.ListRehearsal.of(Path(scratch))
        for owner, rows in sorted(by_list.items()):
            cells = write_rows(change_review.list_file(owner), rows, production, day, rehearsal)
            if write:
                _ = link_rows(owner, cells)
            report.append(f"{owner}: {len(cells)} rows, {cells[0]['#']} to {cells[-1]['#']}" if cells else f"{owner}: 0 rows")
            shown.extend(" | ".join((f"{owner}/{row['#']}", row["Merged"], row[change_review.ITEM], row["Change"],
                                     row[change_review.CHECK])) for row in cells)
    step = max(1, len(shown) // max(1, examples))
    report.extend(shown[::step][:examples])
    return report


class _Options(argparse.Namespace):
    production: Path = Path()
    write: bool = False
    examples: int = 5
    repository: list[str] = []
    default_list: str = ""
    every_item: bool = False


@admitted
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    _ = parser.add_argument("--production", type=Path, required=True, help="the production document")
    _ = parser.add_argument("--write", action="store_true", help="write the lists; without it, rehearse on copies")
    _ = parser.add_argument("--examples", type=int, default=5)
    _ = parser.add_argument("--repository", action="append", required=True, metavar="PATH=LIST",
                            help="a repository and the list that takes its merges; repeat it for each repository")
    _ = parser.add_argument("--default-list", required=True, metavar="LIST",
                            help="the list for an item whose producer has no list")
    _ = parser.add_argument("--every-item", action="store_true",
                            help="give a whole-item row also to items with no change of their own")
    options = parser.parse_args(argv, namespace=_Options())
    repositories: dict[Path, str] = {}
    for pair in options.repository:
        path, separator, name = pair.partition("=")
        if not separator or not path or not name:
            parser.error(f"--repository {pair!r}: give PATH=LIST")
        repositories[Path(path).expanduser()] = name
    names = ListNames(repositories, options.default_list)
    for line in run(options.production, names, write=options.write, examples=options.examples,
                    every_item=options.every_item):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
