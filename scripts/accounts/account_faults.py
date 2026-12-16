"""Hold each Accounts fault; a fault that stays becomes one List bug for brain.

Each notes pass gives every fault a fixed key. A fault must stay for `fault_bug.after_minutes`.
Then the watch files one List bug with a plain title. The state file keeps the bug number; the List shows no fault key.
A repeat read rewrites the one evidence line with no log entry and no unread mark.
When a filed fault ends, its bug gets one line with the end time. A fault that became a hand step of nate
closes its bug after `fault_bug.clean_reads_to_close` clean reads. Every other bug waits for its producer.
A closed bug and the same fault again make a new bug, related to the closed one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from scripts.accounts.status_note import StatusNote
from scripts.lib import atomic_file, conf, file_lock

if TYPE_CHECKING:
    from scripts.production.staff import StaffId, StaffRow, StaffSnapshot

SOURCE = "accounts fault watch"


class _EntryDocument(TypedDict):
    first: str
    last: str
    count: int
    note: str
    filed: bool
    bug: int
    ended: str
    hand: bool
    clean: int


@dataclass(frozen=True)
class Fault:
    key: str
    note: str


@dataclass(frozen=True)
class Entry:
    first: datetime
    last: datetime
    count: int
    note: str
    filed: bool
    bug: int = 0
    ended: datetime | None = None
    hand: bool = False
    clean: int = 0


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
    """The fault has no List bug yet, or its bug cannot be read."""


class FaultList(Protocol):
    def find(self, number: int) -> OpenBug | ClosedBug | NoBug: ...
    def add(self, title: str, evidence: str, related: ClosedBug | NoBug) -> int: ...
    def update(self, bug: OpenBug, evidence: str) -> None: ...
    def end(self, bug: OpenBug, evidence: str) -> None: ...
    def close(self, bug: OpenBug, words: str) -> None: ...


def state_path() -> Path:
    return Path.home() / ".local/state/accounts/account_faults.json"


def _names_mac(key: str) -> bool:
    return re.search(r"\bmac\b", key, re.IGNORECASE) is not None


def machine(key: str) -> str:
    return "Mac" if _names_mac(key) else "natedev"


def fault_key(note: str) -> str:
    """Keep the words and account names of a note; numbers and times change from one read to the next."""
    return " ".join(re.sub(r"(?<![A-Za-z])\d+", "#", note.removeprefix("* ")).split())


def _cause(key: str) -> str:
    """The key without its step clause and without any digits, to match a fault to its later hand step."""
    return re.sub(r"\d+", "#", key.rsplit(";", 1)[0])


def faults(notes: Iterable[str], hand_steps: Iterable[str], *, mac_off: bool) -> tuple[Fault, ...]:
    """Find faults in status notes. Skip hand steps, unknown login results, and faults for a Mac that is off."""
    steps = set(hand_steps)
    found: dict[str, Fault] = {}
    for note in notes:
        if note in steps:
            continue
        key = fault_key(note)
        if isinstance(note, StatusNote):
            if note.login_state_unknown:
                continue
        elif re.fullmatch(r"claude[1-9][0-9]*: usage unavailable; a probe session at #:# failed; login state unknown", key):
            continue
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
        bug, ended, hand, clean = fields.get("bug", 0), fields.get("ended", ""), fields.get("hand", False), fields.get("clean", 0)
        if not (isinstance(first, str) and isinstance(last, str) and isinstance(count, int)
                and isinstance(note, str) and isinstance(filed, bool) and isinstance(bug, int)
                and isinstance(ended, str) and isinstance(hand, bool) and isinstance(clean, int)):
            continue
        try:
            entries[key] = Entry(datetime.fromisoformat(first), datetime.fromisoformat(last), count, note, filed, bug,
                                 datetime.fromisoformat(ended) if ended else None, hand, clean)
        except ValueError:
            continue
    return SavedFaults(checked, entries)


def _write_state(path: Path, checked: datetime, entries: dict[str, Entry]) -> None:
    faults_document = {key: _EntryDocument(first=entry.first.isoformat(timespec="seconds"),
                                           last=entry.last.isoformat(timespec="seconds"),
                                           count=entry.count, note=entry.note, filed=entry.filed, bug=entry.bug,
                                           ended=entry.ended.isoformat(timespec="seconds") if entry.ended else "",
                                           hand=entry.hand, clean=entry.clean)
                       for key, entry in sorted(entries.items())}
    document = {"checked": checked.isoformat(timespec="seconds"), "faults": faults_document}
    atomic_file.write_text_atomic(path, json.dumps(document, indent=1, sort_keys=True) + "\n")


def evidence(entry: Entry, zone: tzinfo) -> str:
    first, last = entry.first.astimezone(zone), entry.last.astimezone(zone)
    reads = "1 read" if entry.count == 1 else f"{entry.count} reads"
    return f"{reads}, first {first:%m-%d %H:%M}, last {last:%m-%d %H:%M}: {entry.note}"


def ended_evidence(entry: Entry, ended: datetime, zone: tzinfo) -> str:
    return f"Ended {ended.astimezone(zone):%m-%d %H:%M}. {evidence(entry, zone)}"


def _gone(entry: Entry, now: datetime, zone: tzinfo, bugs: FaultList, close_after: int) -> Entry:
    """Count one clean read of a filed fault; write its end once; close a hand-step bug after enough clean reads."""
    ended = entry.ended or now
    clean = entry.clean + 1
    closing = entry.hand and clean == close_after
    if entry.ended is None or closing:
        bug = bugs.find(entry.bug)
        if isinstance(bug, OpenBug) and entry.ended is None:
            bugs.end(bug, ended_evidence(entry, ended, zone))
        if isinstance(bug, OpenBug) and closing:
            bugs.close(bug, f"Ended {ended.astimezone(zone):%m-%d %H:%M}: nate did the step, "
                            + f"and {clean} reads since then are clean.")
    return Entry(entry.first, entry.last, entry.count, entry.note, True, entry.bug, ended, entry.hand, clean)


def title(fault: Fault) -> str:
    """Plain words for nate: what is wrong and where, without the cause and step clauses."""
    head = fault.note.split(";", 1)[0].strip()
    subject, separator, wrong = head.partition(": ")
    words = f"{subject} {wrong}" if separator and ";" in fault.note else head
    return f"Accounts page: {words.rstrip(':')} on {machine(fault.key)}"


def watch(found: Iterable[Fault], now: datetime, zone: tzinfo, bugs: FaultList, *,
          hold: timedelta, close_after: int, hand_steps: Iterable[str] = (), path: Path | None = None) -> list[str]:
    """Count each fault; file or update its List bug once it has stayed for the hold time; end and close it."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    with file_lock.exclusive(path.with_suffix(".lock")):
        saved = _read_state(path).entries
        entries: dict[str, Entry] = {}
        current = {fault.key: fault for fault in found}
        steps = {_cause(fault_key(step)) for step in hand_steps}
        for key, entry in saved.items():
            # A fault that went away before the hold makes no bug. A filed fault keeps its counts.
            if key in current or not entry.filed:
                continue
            if _cause(key) in steps:
                entries[key] = Entry(entry.first, entry.last, entry.count, entry.note, True, entry.bug, None, True, 0)
            else:
                entries[key] = _gone(entry, now, zone, bugs, close_after)
        for key, fault in current.items():
            prior = saved.get(key)
            entry = (Entry(now, now, 1, fault.note, False) if prior is None
                     else Entry(prior.first, now, prior.count + 1, fault.note, prior.filed, prior.bug,
                                None, False))
            if now - entry.first < hold:
                entries[key] = entry
                continue
            bug = bugs.find(entry.bug) if entry.bug else NoBug()
            if isinstance(bug, OpenBug):
                entry = Entry(entry.first, now, entry.count, fault.note, True, bug.number)
                bugs.update(bug, evidence(entry, zone))
            elif entry.filed:
                # The bug closed or is gone and the fault is back: start a new hold, related to a closed bug.
                entry = Entry(now, now, 1, fault.note, False, bug.number if isinstance(bug, ClosedBug) else 0)
                entries[key] = entry
                continue
            else:
                number = bugs.add(title(fault), evidence(Entry(entry.first, now, entry.count, fault.note, True), zone),
                                  ClosedBug(entry.bug) if entry.bug else NoBug())
                entry = Entry(entry.first, now, entry.count, fault.note, True, number)
                lines.append(f"account faults: filed List {number}")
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


def _producer(members: StaffSnapshot, name: str) -> StaffRow:
    from scripts.production import staff, the_list

    matches = [row for row in staff.active(members, "producer") if name in row.current_and_former_names]
    if len(matches) != 1:
        raise the_list.ListError(f"{name}: no single producer has this current or former name")
    return matches[0]


@dataclass(frozen=True)
class BrainList:
    """File on the live List: morty keeps it, brain is the owner and producer."""

    def _ids(self) -> tuple[StaffId, StaffId]:
        from scripts.production import staff

        members = staff.snapshot()
        return _producer(members, "morty").id, _producer(members, "brain").id

    def producer_name(self) -> str:
        """Name the producer of the fault bugs; a rename keeps the old name as a former name."""
        from scripts.production import staff

        return _producer(staff.snapshot(), "brain").name

    def find(self, number: int) -> OpenBug | ClosedBug | NoBug:
        from scripts.production import the_list

        keeper, _ = self._ids()
        try:
            item = the_list.load(keeper, f"L{number}")
        except (OSError, ValueError):
            return NoBug()
        return ClosedBug(number) if item.state is the_list.ItemState.CLOSED else OpenBug(number)

    def add(self, title: str, evidence: str, related: ClosedBug | NoBug) -> int:
        from scripts.production import the_list

        keeper, brain = self._ids()
        changes: the_list.ItemChanges = {"producer": brain, "evidence": evidence, "item_type": the_list.ItemType.BUG}
        if isinstance(related, ClosedBug):
            changes["related_to"] = (related.number,)
        return the_list.add(keeper, title, owner=brain, source=SOURCE,
                            changes=changes).number

    def listed(self, number: int) -> ListedBug | None:
        """Read the title and unit of one List bug; an unreadable item gives None."""
        from scripts.production import the_list

        try:
            keeper, _ = self._ids()
            item = the_list.load(keeper, f"L{number}")
        except (OSError, ValueError):
            return None
        return ListedBug(keeper, item.title, item.unit)

    def update(self, bug: OpenBug, evidence: str) -> None:
        from scripts.production import the_list

        keeper, _ = self._ids()
        _ = the_list.refresh_evidence(keeper, f"L{bug.number}", evidence)

    def end(self, bug: OpenBug, evidence: str) -> None:
        from scripts.production import the_list

        keeper, _ = self._ids()
        _ = the_list.update(keeper, f"L{bug.number}", {"evidence": evidence}, source=SOURCE)

    def close(self, bug: OpenBug, words: str) -> None:
        from scripts.production import the_list

        keeper, _ = self._ids()
        _ = the_list.close(keeper, f"L{bug.number}", words, source=SOURCE)


def hold_time() -> timedelta:
    return timedelta(minutes=conf.read("accounts").whole("fault_bug.after_minutes"))


def clean_reads_to_close() -> int:
    return conf.read("accounts").whole("fault_bug.clean_reads_to_close")


def mac_off() -> bool:
    from scripts.mac_test import mac_test

    return mac_test.machine_switched_off("mac")


def run(notes: Iterable[str], hand_steps: Iterable[str], now: datetime, zone: tzinfo) -> list[str]:
    """Watch the faults of one status reading on the live List."""
    steps = tuple(hand_steps)
    return watch(faults(notes, steps, mac_off=mac_off()), now, zone, BrainList(), hold=hold_time(),
                 close_after=clean_reads_to_close(), hand_steps=steps)
