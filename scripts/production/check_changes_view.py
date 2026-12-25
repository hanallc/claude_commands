"""Compare each change that Studio shows on its List item: the live List against the backup of the List stop.

Use: scripts/lib/py -B scripts/production/check_changes_view.py --backup <backup of the stop> --tables <saved tables>
         --moved-at <ISO time with zone> [--permit <class> ...] [--rows <file>] [--json <file>]

The old view is the view that the page server uses during a stop: the item copy of the stop and the change tables.
The new view reads the live items. The program writes only the files of --rows and --json.
Each item gives its count line and one row for each shown change: closed mark, "On main", verdict text, pressed
button, active buttons, state, filed date, log times and the feedback of nate. An item that a person or a program changed
after the move is not a fault of the move: the program lists its differences apart.
Two classes of changes that the old view did not show are always permitted. Each change must be equal in all other facts.
- "newly shown, blank number in the old table": the item named the change, but the change table had no item number.
- "newly shown, withdrawn": the change is withdrawn, and the change table named no other item.
A count line that differs only because of these changes belongs to their class. The class counts only the changes.
Exit 0: no difference, or only permitted classes. Exit 1: a difference. Exit 2: the input is not usable.
A record that the page cannot read or show stops the program with its error.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, TypedDict, cast
from unittest.mock import patch

from scripts.lib.user_zone import user_zone
from scripts.production import change_review, change_routing, item_changes, list_records, record_store, staff, the_list, workflow
from scripts.review_links import list_page, review_items, review_page

SAVED_TABLES = 5
EXAMPLES = 5
BLANK_NUMBER = "newly shown, blank number in the old table"
WITHDRAWN = "newly shown, withdrawn"
ALWAYS_PERMITTED = (BLANK_NUMBER, WITHDRAWN)
ROW = re.compile(r'<li data-studio-change="([^"]+)">(.*?)<form hidden', re.DOTALL)
BUTTON = re.compile(r'<button type="button"([^>]*)>')


class Shown(NamedTuple):
    closed: bool
    main: str
    text: str
    pressed: tuple[str, ...]
    active: tuple[str, ...]
    state: str
    filed: str
    log: tuple[str, ...]
    result: str
    feedback: tuple[str, ...]


class View(NamedTuple):
    counts: dict[str, str]
    rows: dict[tuple[str, str], Shown]
    # The changes that only the new view shows, for the two permitted classes, as the old page shows them with a full link.
    dropped: dict[tuple[str, str], Shown]
    states: dict[str, list_records.ItemState]
    touched: set[str]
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


def shown(body: str, change: review_items.ReviewItem) -> Shown:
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
    return Shown("change-closed" in body, plain(main[1]) if main else "", plain(text[1]) if text else "", tuple(pressed),
                 tuple(active), review_page.linked_change_state(change).name, change.times.filed.isoformat(),
                 tuple(f"{event.time.isoformat()} {event.who}" for event in change.log), plain(notice),
                 tuple(event.words for event in change.log if event.words.casefold().startswith("feedback:")))


def table_row(change: review_items.ReviewItem) -> dict[str, str]:
    assert isinstance(change.source, review_items.ChangeSource)
    return change.source.row


def with_link(change: review_items.ReviewItem, item: list_records.ListItem) -> review_items.ReviewItem:
    assert isinstance(change.source, review_items.ChangeSource)
    return replace(change, source=replace(change.source, row=change.source.row | {change_review.ITEM: item.id}))


def lost_link(change: review_items.ReviewItem, item: list_records.ListItem) -> bool:
    """Tell if the page drops this change of the item for a cause that a permitted class names."""
    number = table_row(change).get(change_review.ITEM, "")
    if table_row(change).get("Verdict") == change_review.WITHDRAWN:
        return number in ("", item.id)
    return not number and change.key in item.reviews


@item_changes.session
def read(moved_at: datetime, newer: Collection[tuple[str, str]] = ()) -> View:
    """Read one view. Give the old view the rows of the new view, so that it can show the rows that it dropped."""
    root = change_routing.review_root()
    zone = user_zone()
    members = staff.snapshot()
    definition = workflow.read()
    records = list_records.scan_list_records(require_root=True)
    # With a source list, a change that the reader cannot read raises its error.
    every = review_items.change_items(root, members, zone=zone, sources=[])
    shown_later: dict[str, list[str]] = {}
    for name, key in newer:
        shown_later.setdefault(name, []).append(key)
    keys = {key for row in records for key in row.item.reviews} | {key for _, key in newer}
    changes = review_page.read_linked_changes(root, keys, members, zone=zone)
    browser = list_page.change_card_browser(root)
    view = View({}, {}, {}, {}, set(), {change.key: table_row(change).get("Verdict", "") for change in every}, len(every))

    def render(item: list_records.ListItem, section: list_page.ItemChangesSection) -> tuple[str, dict[str, Shown]]:
        page = list_page.render_item_changes(item, section, browser, frozenset(), members, definition=definition)
        heading = re.search(r"<h3>(.*?)</h3>", page)
        assert heading is not None
        bodies = {html.unescape(match[1]): match[2] + page[match.end():].partition("</form>")[2].partition("</li>")[0]
                  for match in ROW.finditer(page)}
        return heading[1], {change.key: shown(bodies[change.key], change) for change, _ in section.items}

    # The page makes one reader for each item. One reader for all items reads each repo once.
    with patch.object(change_review, "MainReader", return_value=change_review.MainReader()):
        for row in records:
            item = row.item
            name = f"{row.keeper}/{item.id}"
            view.states[name] = item.state
            if any(entry.time > moved_at for entry in item.log):
                view.touched.add(name)
            # The page shows the history of a closed import and no change rows.
            if the_list.closed_import(item):
                continue
            entry = list_page.ListRecord(row.keeper, item)
            if (section := list_page.item_changes(entry, changes)).items:
                view.counts[name], rows = render(item, section)
                view.rows.update(((name, key), look) for key, look in rows.items())
            dropped = {key: with_link(changes[key], item) for key in shown_later.get(name, ())
                       if (name, key) not in view.rows and key in changes and lost_link(changes[key], item)}
            linked = replace(item, reviews=tuple(dict.fromkeys((*item.reviews, *dropped))))
            if (section := list_page.item_changes(list_page.ListRecord(row.keeper, linked), dropped)).items:
                view.dropped.update(((name, key), look) for key, look in render(item, section)[1].items())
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


def compare(old: View, new: View) -> list[Difference]:
    found: list[Difference] = []
    permitted: dict[str, dict[str, str]] = {}

    def add(name: str, subject: str, label: str, detail: str, *, counted: bool = True) -> None:
        found.append(Difference(label, f"{subject} on {name.rpartition('/')[2]}", detail, name in new.touched, counted))

    def fields(before: Shown, after: Shown) -> str:
        return ", ".join(field for field in Shown._fields if getattr(before, field) != getattr(after, field))

    for name, change in sorted(old.rows.keys() | new.rows.keys()):
        before, after = old.rows.get((name, change)), new.rows.get((name, change))
        verdict = new.verdicts.get(change, "")
        group = kind(verdict)
        if before is None and after is not None:
            label = f"shown now, not before: {look(after)} | {group}"
            if (hidden := old.dropped.get((name, change))) is not None:
                if hidden != after:
                    label += f" | different: {fields(hidden, after)}"
                elif old.verdicts[change] != verdict:
                    label += " | different: verdict"
                else:
                    label = WITHDRAWN if group == "withdrawn" else BLANK_NUMBER
                    permitted.setdefault(name, {})[change] = label
            add(name, change, label, str(after))
        elif after is None and before is not None:
            add(name, change, f"not shown now: was {look(before)} | {group}", str(before))
        elif before is not None and after is not None and before != after:
            add(name, change, f"{look(before)} to {look(after)} | {group} | different: {fields(before, after)}", f"{before} -> {after}")
    for name in sorted(old.counts.keys() | new.counts.keys()):
        before, after = old.counts.get(name, "Changes"), new.counts.get(name, "Changes")
        if before == after:
            continue
        labels = permitted.get(name, {})
        expected = count_line([*(row for (item, _), row in old.rows.items() if item == name),
                               *(new.rows[name, change] for change in labels)]) if labels else before
        explained = after == expected
        add(name, "count line", min(labels.values()) if explained else "count line of an item", f"{before} -> {after}",
            counted=not explained)
    for name in sorted(old.states.keys() & new.states.keys()):
        before, after = old.states[name], new.states[name]
        if before is not after and list_records.ItemState.CLOSED in (before, after):
            add(name, "item", f"item {before.value} to {after.value}", "")
    # No item shows these changes, so the rows above do not find their loss.
    for change in sorted(old.verdicts.keys() - new.verdicts.keys() - {key for _, key in old.rows}):
        verdict = old.verdicts[change]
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
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--backup", type=Path, required=True)
    _ = parser.add_argument("--tables", type=Path, required=True)
    _ = parser.add_argument("--moved-at", type=datetime.fromisoformat, required=True)
    _ = parser.add_argument("--permit", action="append", default=[])
    _ = parser.add_argument("--rows", type=Path)
    _ = parser.add_argument("--json", type=Path)
    options = parser.parse_args(arguments)
    backup = cast(Path, options.backup)
    moved_at = cast(datetime, options.moved_at)
    rows_file = cast(Path | None, options.rows)
    json_file = cast(Path | None, options.json)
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
    remove = record_store.show_lists_from(lambda: record_store.ListView(backup=backup / "list"))
    try:
        if item_changes.moved():
            print("the backup does not show the old view")
            return 2
        old = read(moved_at, new.rows.keys())
    finally:
        remove()
    found = compare(old, new)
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
