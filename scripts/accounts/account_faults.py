"""Hold each Accounts fault; a fault that stays becomes one List bug for brain.

Each notes pass gives every fault a fixed key. A fault must stay for `fault_bug.after_minutes`.
Then the watch files one List bug with the tag `fault:<key id>`. A repeat rewrites the one evidence line.
A closed bug and the same fault again make a new bug, related to the closed one.
"""

from __future__ import annotations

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
_TITLE_CHARS = 90


class _EntryDocument(TypedDict):
    first: str
    last: str
    count: int
    note: str
    filed: bool


@dataclass(frozen=True)
class Fault:
    key: str
    note: str

    @property
    def tag(self) -> str:
        return "fault:" + hashlib.sha256(self.key.encode()).hexdigest()[:10]


@dataclass(frozen=True)
class Entry:
    first: datetime
    last: datetime
    count: int
    note: str
    filed: bool


@dataclass(frozen=True)
class OpenBug:
    number: int


@dataclass(frozen=True)
class ClosedBug:
    number: int


@dataclass(frozen=True)
class NoBug:
    """No List item carries the fault tag."""


class FaultList(Protocol):
    def find(self, tag: str) -> OpenBug | ClosedBug | NoBug: ...
    def add(self, title: str, evidence: str, tag: str, related: ClosedBug | NoBug) -> int: ...
    def update(self, bug: OpenBug, evidence: str) -> None: ...


def state_path() -> Path:
    return Path.home() / ".local/state/accounts/account_faults.json"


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
        if mac_off and re.search(r"\bmac\b", key, re.IGNORECASE):
            continue
        _ = found.setdefault(key, Fault(key, note.removeprefix("* ")))
    return tuple(found.values())


def _read_state(path: Path) -> dict[str, Entry]:
    try:
        document = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}
    entries: dict[str, Entry] = {}
    for key, value in cast(dict[object, object], document).items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        fields = cast(dict[str, object], value)
        first, last, count, note, filed = (fields.get(name) for name in ("first", "last", "count", "note", "filed"))
        if not (isinstance(first, str) and isinstance(last, str) and isinstance(count, int)
                and isinstance(note, str) and isinstance(filed, bool)):
            continue
        try:
            entries[key] = Entry(datetime.fromisoformat(first), datetime.fromisoformat(last), count, note, filed)
        except ValueError:
            continue
    return entries


def _write_state(path: Path, entries: dict[str, Entry]) -> None:
    document = {key: _EntryDocument(first=entry.first.isoformat(timespec="seconds"),
                                    last=entry.last.isoformat(timespec="seconds"),
                                    count=entry.count, note=entry.note, filed=entry.filed)
                for key, entry in sorted(entries.items())}
    atomic_file.write_text_atomic(path, json.dumps(document, indent=1, sort_keys=True) + "\n")


def evidence(entry: Entry, zone: tzinfo) -> str:
    first, last = entry.first.astimezone(zone), entry.last.astimezone(zone)
    reads = "1 read" if entry.count == 1 else f"{entry.count} reads"
    return f"{reads}, first {first:%m-%d %H:%M}, last {last:%m-%d %H:%M}: {entry.note}"


def title(fault: Fault) -> str:
    words = f"Bug: Accounts fault: {fault.note}"
    return words if len(words) <= _TITLE_CHARS else words[:_TITLE_CHARS - 1].rstrip() + "…"


def watch(found: Iterable[Fault], now: datetime, zone: tzinfo, bugs: FaultList, *,
          hold: timedelta, path: Path | None = None) -> list[str]:
    """Count each fault; file or update its List bug once it has stayed for the hold time."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    with file_lock.exclusive(path.with_suffix(".lock")):
        saved = _read_state(path)
        entries: dict[str, Entry] = {}
        current = {fault.key: fault for fault in found}
        for key, entry in saved.items():
            # A fault that went away before the hold makes no bug. A filed fault keeps its counts.
            if key not in current and entry.filed:
                entries[key] = entry
        for key, fault in current.items():
            prior = saved.get(key)
            entry = (Entry(now, now, 1, fault.note, False) if prior is None
                     else Entry(prior.first, now, prior.count + 1, fault.note, prior.filed))
            if now - entry.first < hold:
                entries[key] = entry
                continue
            bug = bugs.find(fault.tag)
            if isinstance(bug, OpenBug) and entry.filed:
                bugs.update(bug, evidence(entry, zone))
            elif isinstance(bug, OpenBug):
                # An open bug from an earlier state file takes this count.
                entry = Entry(entry.first, now, entry.count, fault.note, True)
                bugs.update(bug, evidence(entry, zone))
            elif entry.filed:
                # The bug closed and the fault is back: start a new hold.
                entry = Entry(now, now, 1, fault.note, False)
                entries[key] = entry
                continue
            else:
                entry = Entry(entry.first, now, entry.count, fault.note, True)
                number = bugs.add(title(fault), evidence(entry, zone), fault.tag, bug)
                lines.append(f"account faults: filed List {number} for {fault.tag}")
            entries[key] = entry
        _write_state(path, entries)
    return lines


@dataclass(frozen=True)
class BrainList:
    """File on the live List: morty keeps it, brain is the owner and producer."""

    def _ids(self) -> tuple[StaffId, StaffId]:
        from scripts.production import staff, the_list

        members = staff.snapshot()
        return the_list.producer_id(members, "morty"), the_list.producer_id(members, "brain")

    def find(self, tag: str) -> OpenBug | ClosedBug | NoBug:
        from scripts.production import the_list

        keeper, _ = self._ids()
        tagged = the_list.select_by_tags(the_list.records(keeper, include_closed=True), (the_list.Tag(tag),))
        open_items = [item.number for item in tagged if item.state is not the_list.ItemState.CLOSED]
        if open_items:
            return OpenBug(max(open_items))
        return ClosedBug(max(item.number for item in tagged)) if tagged else NoBug()

    def add(self, title: str, evidence: str, tag: str, related: ClosedBug | NoBug) -> int:
        from scripts.production import the_list

        keeper, brain = self._ids()
        changes: the_list.ItemChanges = {"producer": brain, "evidence": evidence,
                                         "tags": (the_list.Tag(tag),)}
        if isinstance(related, ClosedBug):
            changes["related_to"] = (related.number,)
        return the_list.add(keeper, title, owner=brain, source=SOURCE,
                            changes=changes).number

    def update(self, bug: OpenBug, evidence: str) -> None:
        from scripts.production import the_list

        keeper, _ = self._ids()
        _ = the_list.update(keeper, f"L{bug.number}", {"evidence": evidence}, source=SOURCE)


def run(notes: Iterable[str], hand_steps: Iterable[str], now: datetime, zone: tzinfo) -> list[str]:
    """Watch the faults of one status reading on the live List."""
    from scripts.buildlog import mac_idle

    hold = timedelta(minutes=conf.read("accounts").whole("fault_bug.after_minutes"))
    return watch(faults(notes, hand_steps, mac_off=mac_idle.mac_off_on_purpose()), now, zone, BrainList(), hold=hold)
