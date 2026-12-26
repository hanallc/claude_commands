"""Compare each change that Studio shows on its List item: the live List against the backup of the List stop.

Use: scripts/lib/py -B scripts/production/check_changes_view.py --backup <backup of the stop> --tables <saved tables>
         --moved-at <ISO time with zone> [--permit <class> ...] [--rows <file>] [--json <file>]

The old view is the view that the page server uses during a stop: the item copy of the stop and the change tables.
The new view reads the live items. The program writes no List item and no change table. It writes the files of --rows and
--json, and the "On main" read can write the cache of Git ranges in the state folder.
Each item gives its count line and one row for each shown change. The named facts of a row are the closed mark, title,
new-answer mark, verdict, check text, image, "On main", pressed button, active buttons, state, filed date, log and the
feedback of nate. "row" is the full text of the row and "card" is the full text of the opened change without its age, each with its
links and images. An item that a person or a program changed after the move is not a fault of the move: the program lists its
different facts, newly shown rows, count line and open or closed state apart. A change that the old view does not have at all is also listed
apart, with its count line, if its filed date is not before the day of --moved-at. An old change that the new view does not read or does not show is a difference,
with one exception: a change that is withdrawn now, on an item that changed after the move, is listed apart. --moved-at must not be earlier than the last log event that the move wrote. A later time is safe.
A withdrawn change has no row and no part in the count line. In each view, a row of a withdrawn change is always a difference.
The program compares the title, the filed date, the log and the table cells of each change that is withdrawn in both views. It ignores
an item number that the old table does not have.
Three classes are always permitted. For the two "newly shown" classes, the old view did not show the change, and each change must be equal in all other facts.
- "withdrawn, not shown": a live item names the withdrawn change and does not show it, and its facts are equal. The program prints the count and all the keys.
- "newly shown, blank number in the old table": the item named the change, but the change table had no item number.
- "newly shown, answer read on the item": a blank number, and the new-answer mark is gone because the item keeps the answer as read. Read
  the answers of these changes one time by hand: the program cannot prove that the read mark is correct.
A count line that differs only because of newly shown changes belongs to their class. The class counts only the changes.
Exit 0: no difference, or only permitted classes. Exit 1: a difference. Exit 2: the input is not usable.
A record that the page cannot read or show stops the program with its error and exit 2.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import traceback
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple, TypedDict, cast
from unittest.mock import patch

from scripts.lib.user_zone import user_zone
from scripts.production import change_review, change_routing, item_changes, list_records, record_store, staff, the_list, workflow
from scripts.review_links import change_page, list_page, review_events, review_items, review_page, staff_names

SAVED_TABLES = 5
EXAMPLES = 5
BLANK_NUMBER = "newly shown, blank number in the old table"
WITHDRAWN = "withdrawn, not shown"
ANSWER_READ = "newly shown, answer read on the item"
ALWAYS_PERMITTED = (BLANK_NUMBER, WITHDRAWN, ANSWER_READ)
MOVE_SOURCE = "change move"
# The log is compared as events. The other cell keeps only the names of blank cells.
UNCOMPARED_CELLS = ("Review log", "Saved blank fields")
ROW = re.compile(r'<li data-studio-change="([^"]+)">(.*?)<form hidden', re.DOTALL)
BUTTON = re.compile(r'<button type="button"([^>]*)>')
TARGET = re.compile(r'\b(?:src|href)="([^"]*)"')
AGE = re.compile(r"<time\b.*?</time>", re.DOTALL)
FORM = re.compile(r"<form\b.*?</form>", re.DOTALL)


class Shown(NamedTuple):
    closed: bool
    title: str
    answer: bool
    verdict: str
    check: str
    image: str
    main: str
    text: str
    pressed: tuple[str, ...]
    active: tuple[str, ...]
    state: str
    filed: str
    log: tuple[str, ...]
    result: str
    feedback: tuple[str, ...]
    # The full text and the link and image targets of the row and of the opened change, so that no shown fact is left out.
    row: str
    card: str


class Unshown(NamedTuple):
    """The facts of a withdrawn change, which has no row."""
    title: str
    filed: review_items.ReviewDate
    log: tuple[review_events.ReviewLog, ...]
    cells: dict[str, str]


class View(NamedTuple):
    counts: dict[str, str]
    rows: dict[tuple[str, str], Shown]
    # The changes that only the new view shows, for the permitted classes, as the old page shows them with a full link.
    dropped: dict[tuple[str, str], Shown]
    # The same changes, as the old page shows them when the answers that the new item keeps as read are read.
    dropped_read: dict[tuple[str, str], Shown]
    # The answers of each shown change that the new item keeps as read, with their times.
    read_answers: dict[str, frozenset[tuple[str, datetime]]]
    # The withdrawn changes that the items name and do not show.
    withdrawn: set[tuple[str, str]]
    # The facts of all withdrawn changes, also of those that no item names.
    unshown: dict[str, Unshown]
    states: dict[str, list_records.ItemState]
    touched: set[str]
    move_times: list[datetime]
    verdicts: dict[str, str]
    changes: int


class Difference(NamedTuple):
    label: str
    place: str
    detail: str
    after_move: bool
    # The count line of a permitted change is not one more difference.
    counted: bool = True


# The JSON key "class" is a word of Python, so this type has no class form.
ClassRow = TypedDict("ClassRow", {"class": str, "count": int, "permitted": bool, "examples": list[str]})


class Result(TypedDict):
    time: str
    total_before: int
    total: int
    different: int
    permitted: int
    after_move: int
    classes: list[ClassRow]


def plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def full_text(markup: str) -> str:
    return " ".join((plain(markup), *(html.unescape(match[1]) for match in TARGET.finditer(markup))))


def shown(body: str, change: review_items.ReviewItem, card: str, new_answer: str) -> Shown:
    pressed: list[str] = []
    active: list[str] = []
    for match in BUTTON.finditer(body):
        attributes = match[1]
        label = re.search(r'aria-label="([^"]+)"', attributes)
        assert label is not None
        if 'aria-pressed="true"' in attributes:
            pressed.append(label[1])
        if 'aria-disabled="true"' not in attributes:
            active.append(label[1])
    main = re.search(r'<span class="link-main[^>]*>(.*?)</span>', body)
    text = re.search(r'<span class="change-verdict-text"[^>]*>(.*?)</span>', body)
    notice = body.partition("data-change-notice hidden></span>")[2]
    cells = table_row(change)
    return Shown("change-closed" in body, change.title, new_answer in body, cells.get("Verdict", ""),
                 cells.get("How to check", ""), cells.get("Image", ""), plain(main[1]) if main else "", plain(text[1]) if text else "", tuple(pressed),
                 tuple(active), review_page.linked_change_state(change).name, change.times.filed.isoformat() if isinstance(change.times.filed, datetime) else '',
                 tuple(f"{event.time.isoformat()} {event.who} {event.words}" for event in change.log), plain(notice),
                 tuple(event.words for event in change.log if event.words.casefold().startswith("feedback:")),
                 full_text(body), card)


def table_row(change: review_items.ReviewItem) -> dict[str, str]:
    assert isinstance(change.source, review_items.ChangeSource)
    return change.source.row


def unshown(change: review_items.ReviewItem) -> Unshown:
    cells = {name: value for name, value in table_row(change).items() if value and name not in UNCOMPARED_CELLS}
    return Unshown(change.title, change.times.filed, change.log, cells)


def with_link(change: review_items.ReviewItem, item: list_records.ListItem) -> review_items.ReviewItem:
    assert isinstance(change.source, review_items.ChangeSource)
    return replace(change, source=replace(change.source, row=change.source.row | {change_review.ITEM: item.id}))


@item_changes.session
def read(moved_at: datetime, new: View | None = None) -> View:
    """Read one view. Give the new view to the read of the old view, so that it can show the rows that it dropped."""
    root = change_routing.review_root()
    zone = user_zone()
    members = staff.snapshot()
    definition = workflow.read()
    records = list_records.scan_list_records(require_root=True)
    # With a source list, a change that the reader cannot read raises its error.
    every = review_items.change_items(root, members, zone=zone, sources=[])
    newer: Collection[tuple[str, str]] = new.rows.keys() if new is not None else ()
    read_answers = new.read_answers if new is not None else {}
    shown_later: dict[str, list[str]] = {}
    for name, key in newer:
        shown_later.setdefault(name, []).append(key)
    keys = {key for row in records for key in row.item.reviews} | {key for _, key in newer}
    changes = review_page.read_linked_changes(root, keys, members, zone=zone)
    browser = list_page.change_card_browser(root)
    if browser is None:
        raise FileNotFoundError(f"{root}: without the browser manifest, the page shows no active buttons")
    names = staff_names.StaffNames(members)
    new_answer = list_page.new_answer_html(definition)
    all_unread = review_page.unread_linked_change_answers
    view = View({}, {}, {}, {}, {}, set(), {change.key: unshown(change) for change in every if review_page.withdrawn_change(change)},
                {}, set(), [], {change.key: table_row(change).get("Verdict", "") for change in every}, len(every))

    def card(change: review_items.ReviewItem, target: change_page.LinkedChange) -> str:
        """Give the text of the opened change. Omit its form, whose buttons the row has, and its age, which changes with time."""
        assets: dict[str, str] = {}
        review_page.retain_asset(change, assets)
        inputs = review_page.ReviewBodyInputs(browser, members, 1, assets, zone, names, linked_change=target)
        page = review_page.details(change, inputs, list_copy=review_page.list_review_copy(change))
        first, mark, rest = page.partition("<div data-review-body>")
        return full_text(AGE.sub(" ", first, count=1) + mark + FORM.sub(" ", rest))

    def still_unread(change: review_items.ReviewItem) -> Iterator[review_events.ReviewLog]:
        known = read_answers.get(change.key, frozenset())
        return (answer for answer in all_unread(change) if (answer.words.removeprefix("Answer: "), answer.time) not in known)

    def render(item: list_records.ListItem, section: list_page.ItemChangesSection) -> tuple[str, dict[str, Shown]]:
        unread = frozenset(reply.change.key for reply in list_page.unread_item_replies(item, section).linked)
        page = list_page.render_item_changes(item, section, browser, unread, members, definition=definition)
        heading = re.search(r"<h3>(.*?)</h3>", page)
        assert heading is not None
        bodies = {html.unescape(match[1]): match[2] + page[match.end():].partition("</form>")[2].partition("</li>")[0]
                  for match in ROW.finditer(page)}
        return heading[1], {change.key: shown(bodies[change.key], change, card(change, target), new_answer) for change, target in section.items}

    # The page makes one reader for each item. One reader for all items reads each repo once.
    with patch.object(change_review, "MainReader", return_value=change_review.MainReader()):
        for row in records:
            item = row.item
            name = f"{row.keeper}/{item.id}"
            view.states[name] = item.state
            if any(entry.time > moved_at for entry in item.log):
                view.touched.add(name)
            view.move_times.extend(entry.time for entry in item.log if entry.source == MOVE_SOURCE)
            named = {(name, key) for key in item.reviews if key in changes and review_page.withdrawn_change(changes[key])}
            # The page shows the history of a closed import and no change rows.
            if the_list.closed_import(item):
                view.withdrawn.update(named)
                continue
            entry = list_page.ListRecord(row.keeper, item)
            if (section := list_page.item_changes(entry, changes)).items:
                view.counts[name], rows = render(item, section)
                view.rows.update(((name, key), look) for key, look in rows.items())
                if new is None:
                    for change, _ in section.items:
                        assert isinstance(change.source, review_items.ChangeSource)
                        view.read_answers[change.key] = review_page.read_change_answers(change.source)
            view.withdrawn.update(named - view.rows.keys())
            # The page drops a change that the item names if the change table has no item number.
            dropped = {key: with_link(changes[key], item) for key in shown_later.get(name, ())
                       if (name, key) not in view.rows and key in changes and key in item.reviews
                       and not table_row(changes[key]).get(change_review.ITEM)}
            if (section := list_page.item_changes(entry, dropped)).items:
                view.dropped.update(((name, key), look) for key, look in render(item, section)[1].items())
                with patch.object(review_page, "unread_linked_change_answers", still_unread):
                    view.dropped_read.update(((name, key), look) for key, look in render(item, section)[1].items())
    return view


def kind(verdict: str) -> str:
    if verdict == change_review.WITHDRAWN:
        return "withdrawn"
    if not verdict:
        return "no verdict"
    if verdict.startswith("before Dec "):
        return "backfill close"
    return "works or fine" if change_review.lands(verdict) else "other old verdict"


def look(row: Shown) -> str:
    if row.closed:
        return "closed"
    return {"OPEN": "open", "VALIDATING": "Showrunner checks", "WAITING": "waiting", "DONE": "done, not closed"}[row.state]


def count_line(rows: Iterable[Shown]) -> str:
    closed = [row.closed for row in rows]
    return f"Changes · {sum(closed)} of {len(closed)} closed"


def compare(old: View, new: View, moved_on: date) -> list[Difference]:
    found: list[Difference] = []
    permitted: dict[str, dict[str, str]] = {}
    filed_later: dict[str, set[str]] = {}
    old_verdicts = {key: row.verdict for (_, key), row in old.rows.items()} | old.verdicts
    lost = old_verdicts.keys() - new.verdicts.keys() - {key for _, key in new.rows}

    def add(name: str, subject: str, label: str, detail: str, *, after_move: bool, counted: bool = True) -> None:
        found.append(Difference(label, f"{subject} on {name.rpartition('/')[2]}", detail, after_move, counted))

    def fields(before: Shown, after: Shown) -> str:
        return ", ".join(field for field in Shown._fields if getattr(before, field) != getattr(after, field))

    for name, change in sorted(old.rows.keys() | new.rows.keys()):
        before, after = old.rows.get((name, change)), new.rows.get((name, change))
        verdict = new.verdicts.get(change, "")
        group = kind(verdict)
        touched = name in new.touched
        if before is None and after is not None:
            label = f"shown now, not before: {look(after)} | {group}"
            if change not in old_verdicts:
                if touched := after.filed != "" and datetime.fromisoformat(after.filed).astimezone(user_zone()).date() >= moved_on:
                    filed_later.setdefault(name, set()).add(change)
                else:
                    label = f"filed before the move, not in the old view: {look(after)} | {group}"
            elif (hidden := old.dropped.get((name, change))) is not None:
                if hidden == after:
                    label = BLANK_NUMBER
                elif hidden.answer and not after.answer and old.dropped_read[name, change] == after:
                    label = ANSWER_READ
                else:
                    label += f" | different: {fields(hidden, after)}"
                if label in ALWAYS_PERMITTED:
                    permitted.setdefault(name, {})[change] = label
            add(name, change, label, str(after), after_move=touched)
        elif after is None and before is not None:
            # The last loop gives one line for a lost change, also when its item changed after the move.
            if change not in lost:
                # A person can withdraw a change after the move. No other change can go from the view.
                add(name, change, f"not shown now: was {look(before)} | {group}", str(before),
                    after_move=touched and (name, change) in new.withdrawn)
        elif before is not None and after is not None and before != after:
            add(name, change, f"{look(before)} to {look(after)} | {group} | different: {fields(before, after)}", f"{before} -> {after}",
                after_move=touched)
    for label, view in (("old", old), ("new", new)):
        for (name, change), row in sorted(view.rows.items()):
            if row.verdict == change_review.WITHDRAWN:
                add(name, change, f"withdrawn, but shown in the {label} view", str(row), after_move=False)
    changed: dict[str, tuple[str, str]] = {}
    for change in old.unshown.keys() & new.unshown.keys():
        before, after = old.unshown[change], new.unshown[change]
        if not before.cells.get(change_review.ITEM):
            after = after._replace(cells={name: value for name, value in after.cells.items() if name != change_review.ITEM})
        if different := [field for field in Unshown._fields if getattr(before, field) != getattr(after, field)]:
            changed[change] = f"withdrawn | different: {', '.join(different)}", f"{before} -> {after}"
    for name, change in sorted(new.withdrawn):
        label, detail = changed.get(change, (WITHDRAWN, ""))
        if change not in old_verdicts and not (isinstance(filed := new.unshown[change].filed, datetime)
                                               and filed.astimezone(user_zone()).date() >= moved_on):
            label = "filed before the move, not in the old view: withdrawn"
        add(name, change, label, detail, after_move=change in changed and name in new.touched)
    for change in sorted(changed.keys() - {key for _, key in new.withdrawn}):
        label, detail = changed[change]
        found.append(Difference(f"shown on no item | {label}", change, detail, False))
    for name, change in sorted(old.withdrawn - new.withdrawn - new.rows.keys()):
        if change not in lost:
            add(name, change, "withdrawn, and the item does not name it now", "", after_move=False)
    for name in sorted(old.counts.keys() | new.counts.keys()):
        before, after = old.counts.get(name, "Changes"), new.counts.get(name, "Changes")
        if before == after:
            continue
        labels, later = permitted.get(name, {}), filed_later.get(name, set())
        known = labels.keys() | later
        expected = count_line([*(row for (item, _), row in old.rows.items() if item == name),
                               *(new.rows[name, change] for change in known)]) if known else before
        explained = after == expected
        by_class = explained and not later
        add(name, "count line", min(labels.values()) if by_class else "count line of an item", f"{before} -> {after}",
            after_move=name in new.touched or explained and bool(later), counted=not by_class)
    for name in sorted(old.states.keys() & new.states.keys()):
        before, after = old.states[name], new.states[name]
        if before is not after and list_records.ItemState.CLOSED in (before, after):
            add(name, "item", f"item {before.value} to {after.value}", "", after_move=name in new.touched)
    # No item shows these changes, so the rows above do not find a different verdict.
    for change in sorted((old.verdicts.keys() & new.verdicts.keys()) - {key for _, key in old.rows.keys() | new.rows.keys()}):
        before, after = old.verdicts[change], new.verdicts[change]
        if before != after:
            found.append(Difference(f"shown on no item | {kind(before)} to {kind(after)} | different: verdict", change,
                                    f"{before} -> {after}", False))
    for change in sorted(lost):
        verdict = old_verdicts[change]
        found.append(Difference(f"not read now | {kind(verdict)}", change, verdict, False))
    return found


def print_views(old: View, new: View) -> None:
    states = Counter((old.states[name].value, new.states[name].value) for name in old.states.keys() & new.states.keys()
                     if old.states[name] != new.states[name] and name not in new.touched)
    print(f"changes: old view {old.changes}, new view {new.changes}")
    print(f"changes shown on items: old view {len(old.rows)}, new view {len(new.rows)}; items with a count line: {len(old.counts)}, {len(new.counts)}")
    for label, view in (("old", old), ("new", new)):
        rows = view.rows.values()
        print(f"{label} view: closed {sum(row.closed for row in rows)}, not closed {sum(not row.closed for row in rows)}, "
              + f"with an active Works button {sum('Works' in row.active for row in rows)}, "
              + f"not closed with an active Works button {sum(not row.closed and 'Works' in row.active for row in rows)}, "
              + f"withdrawn changes shown {sum(kind(view.verdicts.get(key, '')) == 'withdrawn' for _, key in view.rows)}")
    print("item states that differ, for information:", dict(states))


def summarize(time: str, old: View, new: View, found: list[Difference], permits: list[str]) -> Result:
    places: dict[str, list[str]] = {}
    for difference in found:
        if difference.counted and not difference.after_move:
            places.setdefault(difference.label, []).append(difference.place)
    classes: list[ClassRow] = [
        {"class": label, "count": len(names), "permitted": label in permits or label in ALWAYS_PERMITTED,
         "examples": names if label in ALWAYS_PERMITTED else names[:EXAMPLES]}
        for label, names in sorted(places.items(), key=lambda entry: -len(entry[1]))]
    return {"time": time, "total_before": old.changes, "total": new.changes,
            "different": sum(row["count"] for row in classes if not row["permitted"]),
            "permitted": sum(row["count"] for row in classes if row["permitted"]),
            "after_move": sum(difference.counted and difference.after_move for difference in found), "classes": classes}


def main(arguments: list[str] | None = None) -> int:
    options = read_options(arguments)
    try:
        return check(options)
    # Without this, Python ends with exit 1, which means a difference.
    except Exception:
        traceback.print_exc()
        return 2


def read_options(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--backup", type=Path, required=True)
    _ = parser.add_argument("--tables", type=Path, required=True)
    _ = parser.add_argument("--moved-at", type=datetime.fromisoformat, required=True)
    _ = parser.add_argument("--permit", action="append", default=[])
    _ = parser.add_argument("--rows", type=Path)
    _ = parser.add_argument("--json", type=Path)
    return parser.parse_args(arguments)


def check(options: argparse.Namespace) -> int:
    backup = cast(Path, options.backup)
    moved_at = cast(datetime, options.moved_at)
    rows_file = cast(Path | None, options.rows)
    json_file = cast(Path | None, options.json)
    if moved_at.utcoffset() is None:
        print("--moved-at has no zone")
        return 2
    saved = sorted(cast(Path, options.tables).glob("*/change-review - *.md"))
    if len(saved) != SAVED_TABLES or not (backup / "list").is_dir():
        print("the saved tables or the backup are not complete")
        return 2
    for path in saved:
        if path.read_bytes() != (change_review.lists_directory() / path.name).read_bytes():
            print(f"{path.name}: the change table is not the table of the move")
            return 2
    if not item_changes.moved():
        print("the List does not hold the changes")
        return 2
    time = datetime.now(user_zone()).isoformat()
    new = read(moved_at)
    if new.move_times and (last := max(new.move_times)) > moved_at:
        print(f"--moved-at is earlier than the move, which wrote a log event at {last.isoformat()}")
        return 2
    remove = record_store.show_lists_from(lambda: record_store.ListView(backup=backup / "list"))
    try:
        if item_changes.moved():
            print("the backup does not show the old view")
            return 2
        old = read(moved_at, new)
    finally:
        remove()
    found = compare(old, new, moved_at.astimezone(user_zone()).date())
    result = summarize(time, old, new, found, cast(list[str], options.permit))
    print_views(old, new)
    for row in result["classes"]:
        print(f"{'PERMITTED' if row['permitted'] else 'DIFFERENT'} {row['count']} | {row['class']} | {'; '.join(row['examples'])}")
    later = Counter(difference.label for difference in found if difference.counted and difference.after_move)
    for label, count in later.most_common():
        print(f"CHANGED AFTER THE MOVE {count} | {label}")
    if rows_file is not None:
        _ = rows_file.write_text("".join("\t".join((difference.label, "after the move" if difference.after_move else "",
                                                    difference.place, difference.detail)) + "\n" for difference in found))
    if json_file is not None:
        _ = json_file.write_text(json.dumps(result, indent=1) + "\n")
    print(f"{'FAIL' if result['different'] else 'PASS'}: {result['total']} changes; {result['different']} different, "
          + f"{result['permitted']} permitted, {result['after_move']} on items that changed after the move")
    return 1 if result["different"] else 0


if __name__ == "__main__":
    sys.exit(main())
