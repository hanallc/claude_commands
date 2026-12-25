"""Send Accounts fault alerts to the current duty holder after the hold, at each repeat, and when the fault clears."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import TypedDict, cast

from scripts.accounts.status_note import StatusNote, UsageAlertRule, UsageFailure
from scripts.alerts import active as alert_state, registry, switch
from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import shown_time

ACCOUNT_FAULT_ALERT = 75
FIRST_ACTION = "If none is open, make one List item to fix the bug, and assign it."


class _EntryDocument(TypedDict):
    first: str
    last: str
    count: int
    note: str
    last_alert: str
    ended: str
    clean: int
    first_failed_attempt: str


@dataclass(frozen=True)
class Fault:
    key: str
    note: str
    usage_failure: UsageFailure = UsageAlertRule.HOLD_ONLY


@dataclass(frozen=True)
class Entry:
    first: datetime
    last: datetime
    count: int
    note: str
    last_alert: datetime | None = None
    ended: datetime | None = None
    clean: int = 0
    first_failed_attempt: UsageFailure = UsageAlertRule.HOLD_ONLY


@dataclass(frozen=True)
class ActiveFault:
    """One fault of the current reading, for the Active faults view."""

    note: str
    machine: str
    first: datetime
    last: datetime
    count: int
    last_alert: datetime | None
    alert_at: datetime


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
        failure = note.usage_failure if isinstance(note, StatusNote) else UsageAlertRule.HOLD_ONLY
        _ = found.setdefault(key, Fault(key, note.removeprefix("* "), failure))
    return tuple(found.values())


@dataclass(frozen=True)
class SavedFaults:
    """The time of the last watch pass and each held or alerted fault."""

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
        first, last, count, note = (fields.get(name) for name in ("first", "last", "count", "note"))
        last_alert, ended, clean = fields.get("last_alert", ""), fields.get("ended", ""), fields.get("clean", 0)
        if not (isinstance(first, str) and isinstance(last, str) and isinstance(count, int)
                and isinstance(note, str) and isinstance(last_alert, str)
                and isinstance(ended, str) and isinstance(clean, int)):
            continue
        try:
            attempt = fields.get("first_failed_attempt")
            failed = datetime.fromisoformat(attempt) if isinstance(attempt, str) and attempt else UsageAlertRule.HOLD_ONLY
            entries[key] = Entry(datetime.fromisoformat(first), datetime.fromisoformat(last), count, note,
                                 datetime.fromisoformat(last_alert) if last_alert else None,
                                 datetime.fromisoformat(ended) if ended else None, clean, failed)
        except ValueError:
            continue
    return SavedFaults(checked, entries)


def _write_state(path: Path, checked: datetime, entries: dict[str, Entry]) -> None:
    faults_document = {key: _EntryDocument(first=entry.first.isoformat(), last=entry.last.isoformat(),
                                           count=entry.count, note=entry.note,
                                           last_alert=entry.last_alert.isoformat() if entry.last_alert else "",
                                           ended=entry.ended.isoformat() if entry.ended else "", clean=entry.clean,
                                           first_failed_attempt=entry.first_failed_attempt.isoformat()
                                           if isinstance(entry.first_failed_attempt, datetime) else "")
                       for key, entry in sorted(entries.items())}
    document = {"checked": checked.isoformat(), "faults": faults_document}
    atomic_file.write_text_atomic(path, json.dumps(document, indent=1, sort_keys=True) + "\n")


def title(fault: Fault) -> str:
    """Name the fault and machine in the List item title."""
    head = fault.note.split(";", 1)[0].strip()
    subject, separator, wrong = head.partition(": ")
    words = f"{subject} {wrong}" if separator and ";" in fault.note else head
    return f"Accounts page: {words.rstrip(':')} on {machine(fault.key)}"


def _fault_line(key: str, entry: Entry, first: str) -> str:
    reads = "1 read" if entry.count == 1 else f"{entry.count} reads"
    return f"Accounts fault on {machine(key)} since {first}, {reads}: {entry.note}"


def _notice(key: str, entry: Entry, repeat: timedelta, zone: tzinfo) -> str:
    line = _fault_line(key, entry, shown_time(entry.first, zone, labeled=True))
    interval = registry.shown_value(registry.Unit.MINUTES, repeat.total_seconds() / 60)
    cadence = f"Alert 75 (Accounts fault). It repeats every {interval} while the fault stays."
    if entry.last_alert is not None:
        return line + "\nThe fault is still there. Do not make a second List item.\n" + cadence
    name = title(Fault(key, entry.note))
    lookup = f'First look for an open List item for this fault (title "{name}").'
    return "\n".join((line, lookup + " If one is open, add this read to it.", FIRST_ACTION, cadence))


def _sync_active(entries: dict[str, Entry], close_after: int, *, enabled: bool) -> None:
    sent = [(key, entry) for key, entry in entries.items() if entry.last_alert is not None]
    if not enabled or not sent:
        alert_state.clear(ACCOUNT_FAULT_ALERT)
        return
    alert_state.record(ACCOUNT_FAULT_ALERT, alert_state.ActiveAlert(
        happened=f"{len(sent)} Accounts fault{'s' if len(sent) != 1 else ''}",
        since=min(entry.first.timestamp() for _, entry in sent),
        action="Find the open List item for each fault. " + FIRST_ACTION,
        notice="\n".join(_fault_line(key, entry, alert_state.time_mark(entry.first.timestamp())) for key, entry in sent),
        sent_to="account-faults duty", clears=f"{close_after} clean reads."))


def watch(found: Iterable[Fault], now: datetime, send: Callable[[str], None], *, zone: tzinfo,
          hold: timedelta, repeat: timedelta, close_after: int, hand_steps: Iterable[str] = (),
          enabled: bool = True, path: Path | None = None) -> list[str]:
    """Count each fault and send the alerts due on this read."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []

    def deliver(message: str) -> bool:
        try:
            send(message)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            lines.append("account faults: alert failed: " + " ".join(str(error).splitlines()))
            return False
        lines.append("account faults: sent alert 75")
        return True

    with file_lock.exclusive(path.with_suffix(".lock")):
        saved = _read_state(path).entries
        entries: dict[str, Entry] = {}
        current = {fault.key: fault for fault in found}
        steps = {_cause(fault_key(step)) for step in hand_steps}
        for key in dict.fromkeys((*saved, *current)):
            prior, fault = saved.get(key), current.get(key)
            confirmed = True
            if fault is not None:
                first_attempt = prior.first_failed_attempt if prior else UsageAlertRule.HOLD_ONLY
                failure = fault.usage_failure
                if isinstance(failure, datetime):
                    if not isinstance(first_attempt, datetime):
                        first_attempt = failure
                    confirmed = failure > first_attempt
                elif failure is UsageAlertRule.READ_IN_PROGRESS:
                    confirmed = False
                entry = (Entry(now, now, 1, fault.note, first_failed_attempt=first_attempt) if prior is None else
                         Entry(prior.first, now, prior.count + 1, fault.note, prior.last_alert,
                               first_failed_attempt=first_attempt))
            elif prior is None or prior.last_alert is None:
                continue
            elif _cause(key) in steps:
                entry = replace(prior, ended=None, clean=0)
            else:
                ended = prior.ended or now
                clean = prior.clean + 1
                if clean >= close_after:
                    ended_at = shown_time(ended, zone, labeled=True)
                    message = (f"Accounts fault on {machine(key)} is gone since {ended_at} "
                               f"({clean} clean reads): {prior.note}\nAlert 75 (Accounts fault).")
                    if not enabled or deliver(message):
                        continue
                entries[key] = replace(prior, ended=ended, clean=clean)
                continue
            if (enabled and now - entry.first >= hold
                    and (confirmed if entry.last_alert is None else now - entry.last_alert >= repeat)
                    and deliver(_notice(key, entry, repeat, zone))):
                entry = replace(entry, last_alert=now)
            entries[key] = entry
        _write_state(path, now, entries)
        _sync_active(entries, close_after, enabled=enabled)
    return lines


def active(hold: timedelta, path: Path | None = None) -> list[ActiveFault]:
    """Show the faults from the last read, oldest first."""
    saved = _read_state(path or state_path())
    return [ActiveFault(entry.note, machine(key), entry.first, entry.last, entry.count, entry.last_alert, entry.first + hold)
            for key, entry in sorted(saved.entries.items(), key=lambda item: (item[1].first, item[0]))
            if entry.last == saved.checked]


def hold_time() -> timedelta:
    return timedelta(minutes=conf.read("accounts").whole("fault_bug.after_minutes"))


def clean_reads_to_close() -> int:
    return conf.read("accounts").whole("fault_bug.clean_reads_to_close")


def mac_off() -> bool:
    from scripts.mac_test import mac_test

    return mac_test.machine_switched_off("mac")


def _send_alert(message: str) -> None:
    from scripts.production import duty_alert, staff, unrouted_alert

    recipient = duty_alert.recipient(staff.Duty.ACCOUNT_FAULTS)
    if recipient.missing_duty is not None:
        raise ValueError(f"No staff row holds {recipient.missing_duty}.")
    unrouted_alert.send_message(recipient.address, Path(__file__).stem, message)


def run(notes: Iterable[str], hand_steps: Iterable[str], now: datetime, zone: tzinfo) -> list[str]:
    """Watch the faults from one status read and send the alerts due."""
    steps = tuple(hand_steps)
    repeat = timedelta(minutes=conf.read("accounts").whole("fault_bug.repeat_minutes"))
    return watch(faults(notes, steps, mac_off=mac_off()), now, _send_alert, zone=zone,
                 hold=hold_time(), repeat=repeat, close_after=clean_reads_to_close(), hand_steps=steps,
                 enabled=switch.allowed(ACCOUNT_FAULT_ALERT))
