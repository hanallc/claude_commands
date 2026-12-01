"""Hold each Accounts fault; a fault that stays becomes one List bug for brain.

Each notes pass gives every fault a fixed key. A fault must stay for `fault_bug.after_minutes`.
Then the watch files one List bug with the fault id field. A repeat rewrites the one evidence line.
A closed bug and the same fault again make a new bug, related to the closed one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from scripts.lib import atomic_file, conf, file_lock

if TYPE_CHECKING:
    from scripts.production.staff import StaffId

SOURCE = "accounts fault watch"


class _EntryDocument(TypedDict):
    first: str
    last: str
    count: int
    note: str
    filed: bool
    bug: int


@dataclass(frozen=True)
class Fault:
    key: str
    note: str

    @property
    def fault_id(self) -> str:
        return hashlib.sha256(self.key.encode()).hexdigest()[:10]


@dataclass(frozen=True)
class Entry:
    first: datetime
    last: datetime
    count: int
    note: str
    filed: bool
    bug: int = 0


@dataclass(frozen=True)
class ActiveFault:
    """One fault of the current reading, for the Active faults view."""

    note: str
    machine: str
    first: datetime
    last: datetime
    count: int
    bug: int
    bug_at: datetime


@dataclass(frozen=True)
class ListedBug:
    keeper: str
    title: str
    unit: str


@dataclass(frozen=True)
class OpenBug:
    number: int


@dataclass(frozen=True)
class ClosedBug:
    number: int


@dataclass(frozen=True)
class NoBug:
    """No List item carries the fault id."""


class FaultList(Protocol):
    def find(self, fault_id: str) -> OpenBug | ClosedBug | NoBug: ...
    def add(self, title: str, evidence: str, fault_id: str, related: ClosedBug | NoBug) -> int: ...
    def update(self, bug: OpenBug, evidence: str) -> None: ...


def state_path() -> Path:
    return Path.home() / ".local/state/accounts/account_faults.json"


def _names_mac(key: str) -> bool:
    return re.search(r"\bmac\b", key, re.IGNORECASE) is not None


def machine(key: str) -> str:
    return "Mac" if _names_mac(key) else "natedev"


def fault_key(note: str) -> str:
    """Keep the words of a note; numbers and times change from one read to the next."""
    return " ".join(re.sub(r"\d+", "#", note.removeprefix("* ")).split())


def faults(notes: Iterable[str], hand_steps: Iterable[str], *, mac_off: bool) -> tuple[Fault, ...]:
    """A fault is a note that is not a hand step; a Mac that nate turned off makes no fault."""
    steps = set(hand_steps)
    found: dict[str, Fault] = {}
    for note in notes:
        if note in steps:
            continue
        key = fault_key(note)
        if mac_off and _names_mac(key):
            continue
        _ = found.setdefault(key, Fault(key, note.removeprefix("* ")))
    return tuple(found.values())


@dataclass(frozen=True)
class SavedFaults:
    """The time of the last watch pass and each held or filed fault."""

    checked: datetime | None
    entries: dict[str, Entry]


def _read_state(path: Path) -> SavedFaults:
    try:
        document = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return SavedFaults(None, {})
    if not isinstance(document, dict):
        return SavedFaults(None, {})
    fields = cast(dict[str, object], document)
    checked_text, saved = fields.get("checked"), fields.get("faults")
    try:
        checked = datetime.fromisoformat(checked_text) if isinstance(checked_text, str) else None
    except ValueError:
        checked = None
    entries: dict[str, Entry] = {}
    for key, value in (cast(dict[object, object], saved).items() if isinstance(saved, dict) else ()):
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        fields = cast(dict[str, object], value)
        first, last, count, note, filed = (fields.get(name) for name in ("first", "last", "count", "note", "filed"))
        bug = fields.get("bug", 0)
        if not (isinstance(first, str) and isinstance(last, str) and isinstance(count, int)
                and isinstance(note, str) and isinstance(filed, bool) and isinstance(bug, int)):
            continue
        try:
            entries[key] = Entry(datetime.fromisoformat(first), datetime.fromisoformat(last), count, note, filed, bug)
        except ValueError:
            continue
    return SavedFaults(checked, entries)


def _write_state(path: Path, checked: datetime, entries: dict[str, Entry]) -> None:
    faults_document = {key: _EntryDocument(first=entry.first.isoformat(timespec="seconds"),
                                           last=entry.last.isoformat(timespec="seconds"),
                                           count=entry.count, note=entry.note, filed=entry.filed, bug=entry.bug)
                       for key, entry in sorted(entries.items())}
    document = {"checked": checked.isoformat(timespec="seconds"), "faults": faults_document}
    atomic_file.write_text_atomic(path, json.dumps(document, indent=1, sort_keys=True) + "\n")


def evidence(entry: Entry, zone: tzinfo) -> str:
    first, last = entry.first.astimezone(zone), entry.last.astimezone(zone)
    reads = "1 read" if entry.count == 1 else f"{entry.count} reads"
    return f"{reads}, first {first:%m-%d %H:%M}, last {last:%m-%d %H:%M}: {entry.note}"


def title(fault: Fault) -> str:
    return f"Bug: Accounts fault: {fault.note}"


def watch(found: Iterable[Fault], now: datetime, zone: tzinfo, bugs: FaultList, *,
          hold: timedelta, path: Path | None = None) -> list[str]:
    """Count each fault; file or update its List bug once it has stayed for the hold time."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    with file_lock.exclusive(path.with_suffix(".lock")):
        saved = _read_state(path).entries
        entries: dict[str, Entry] = {}
        current = {fault.key: fault for fault in found}
        for key, entry in saved.items():
            # A fault that went away before the hold makes no bug. A filed fault keeps its counts.
            if key not in current and entry.filed:
                entries[key] = entry
        for key, fault in current.items():
            prior = saved.get(key)
            entry = (Entry(now, now, 1, fault.note, False) if prior is None
                     else Entry(prior.first, now, prior.count + 1, fault.note, prior.filed, prior.bug))
            if now - entry.first < hold:
                entries[key] = entry
                continue
            bug = bugs.find(fault.fault_id)
            if isinstance(bug, OpenBug):
                # An open bug from an earlier state file also takes this count.
                entry = Entry(entry.first, now, entry.count, fault.note, True, bug.number)
                bugs.update(bug, evidence(entry, zone))
            elif entry.filed:
                # The bug closed and the fault is back: start a new hold.
                entry = Entry(now, now, 1, fault.note, False)
                entries[key] = entry
                continue
            else:
                number = bugs.add(title(fault), evidence(Entry(entry.first, now, entry.count, fault.note, True), zone),
                                  fault.fault_id, bug)
                entry = Entry(entry.first, now, entry.count, fault.note, True, number)
                lines.append(f"account faults: filed List {number} for fault {fault.fault_id}")
            entries[key] = entry
        _write_state(path, now, entries)
    return lines


def active(hold: timedelta, path: Path | None = None) -> list[ActiveFault]:
    """The faults that the last watch pass saw, oldest first, with their counts and bugs."""
    saved = _read_state(path or state_path())
    return [ActiveFault(entry.note, machine(key), entry.first, entry.last, entry.count,
                        entry.bug if entry.filed else 0, entry.first + hold)
            for key, entry in sorted(saved.entries.items(), key=lambda item: (item[1].first, item[0]))
            if entry.last == saved.checked]


@dataclass(frozen=True)
class BrainList:
    """File on the live List: morty keeps it, brain is the owner and producer."""

    def ids(self) -> tuple[StaffId, StaffId]:
        from scripts.production import staff, the_list

        members = staff.snapshot()
        return the_list.producer_id(members, "morty"), the_list.producer_id(members, "brain")

    def find(self, fault_id: str) -> OpenBug | ClosedBug | NoBug:
        from scripts.production import the_list

        keeper, _ = self.ids()
        bugs = [item for item in the_list.records(keeper, include_closed=True) if item.fault_id == fault_id]
        open_items = [item.number for item in bugs if item.state is not the_list.ItemState.CLOSED]
        if open_items:
            return OpenBug(max(open_items))
        return ClosedBug(max(item.number for item in bugs)) if bugs else NoBug()

    def add(self, title: str, evidence: str, fault_id: str, related: ClosedBug | NoBug) -> int:
        from scripts.production import the_list

        keeper, brain = self.ids()
        changes: the_list.ItemChanges = {"producer": brain, "evidence": evidence, "fault_id": fault_id}
        if isinstance(related, ClosedBug):
            changes["related_to"] = (related.number,)
        return the_list.add(keeper, title, owner=brain, source=SOURCE,
                            changes=changes).number

    def listed(self, number: int) -> ListedBug | None:
        """Read the title and unit of one List bug; an unreadable item gives None."""
        from scripts.production import the_list

        try:
            keeper, _ = self.ids()
            item = the_list.load(keeper, f"L{number}")
        except (OSError, ValueError):
            return None
        return ListedBug(keeper, item.title, item.unit)

    def update(self, bug: OpenBug, evidence: str) -> None:
        from scripts.production import the_list

        keeper, _ = self.ids()
        _ = the_list.update(keeper, f"L{bug.number}", {"evidence": evidence}, source=SOURCE)


def hold_time() -> timedelta:
    return timedelta(minutes=conf.read("accounts").whole("fault_bug.after_minutes"))


def mac_off() -> bool:
    from scripts.buildlog import mac_idle

    return mac_idle.mac_off_on_purpose()


def run(notes: Iterable[str], hand_steps: Iterable[str], now: datetime, zone: tzinfo) -> list[str]:
    """Watch the faults of one status reading on the live List."""
    return watch(faults(notes, hand_steps, mac_off=mac_off()), now, zone, BrainList(), hold=hold_time())


_OLD_FAULT_TAG = re.compile(r"fault:([0-9a-f]{10})")


def move_fault_tags(keeper: StaffId, *, write: bool) -> list[str]:
    """Move each old `fault:<id>` tag into the fault id field. Without write, only list the moves."""
    from scripts.production import the_list

    lines: list[str] = []
    for item in the_list.records(keeper, include_closed=True):
        for tag in item.tags:
            if (found := _OLD_FAULT_TAG.fullmatch(tag.text)) is None:
                continue
            lines.append(f"List item {item.number}: tag {tag.text} moves to fault id {found[1]}")
            if write:
                _ = the_list.update(keeper, item.id, {"fault_id": found[1]}, source=SOURCE)
                _ = the_list.remove_tag(keeper, item.id, tag, source=SOURCE)
    return lines or ["No List item has a fault tag."]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    move = commands.add_parser("move-fault-tags", help="move old fault tags into the fault id field")
    _ = move.add_argument("--write", action="store_true", help="write the moves; without it, only list them")
    arguments = parser.parse_args(argv)
    keeper, _ = BrainList().ids()
    print("\n".join(move_fault_tags(keeper, write=cast(bool, arguments.write))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
