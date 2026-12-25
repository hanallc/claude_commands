#!/usr/bin/env python3
"""Send each producer one fixed message about its top priority item at a set interval.

The session notifier starts one run each hour. See "Producer wakeup" in docs/as-built/session-notifier.md.
"""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import math
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import cast

from scripts.lib import conf, file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import send_budget, send_result, session_send
from scripts.production import duty_alert, staff, unrouted_alert


SENDER = "producer-wakeup"
SUMMARY = "Top priority item check"
MESSAGE = """\
Timer for all producers, ordered by nate. This is not a message of nate and it gives no approval. What are you doing to drive your top priority item to completion?
1. Read the time.
2. Read your top priority item with `the_list.py top-priority`, and each linked item that is not Delivered or Closed.
3. Ask the showrunner of each open item: who works on it now, the next step, its time and each block. A read of the rows alone is not the check.
4. Drive each item that has no worker, no next step, a passed time, a block or a wait for you.
5. Look for work that can run in parallel and for ready work that waits for a merge. Send one proposal to the showrunner for each gap.
6. Correct each List row that is not true.
7. Write one line in your work record.
8. Tell nate only a thing that is his. With no news, end with "—" alone.
"""
HEALTH_COMMAND = "zsh ~/.claude/scripts/message/notifier.sh health producer-wakeup"
NEVER = datetime.min.replace(tzinfo=UTC)

type AcceptedSendTimes = dict[staff.StaffId, datetime]


class WakeupOutcome(Enum):
    """What one send did for the producer."""

    ACCEPTED = auto()
    # An earlier message still waits, or it arrived inside the repeat window.
    SKIPPED = auto()
    # The message can still arrive, so the job sends no second one inside the interval.
    UNCONFIRMED = auto()
    FAILED = auto()


OUTCOMES: Mapping[send_result.Outcome, WakeupOutcome] = {
    "sent": WakeupOutcome.ACCEPTED,
    "kept": WakeupOutcome.ACCEPTED,
    "queued": WakeupOutcome.ACCEPTED,
    "skipped": WakeupOutcome.SKIPPED,
    "pending": WakeupOutcome.UNCONFIRMED,
}


@dataclass(frozen=True)
class WakeupSend:
    outcome: WakeupOutcome
    report: str


def state_folder() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / SENDER


def read_times(path: Path, now: datetime) -> AcceptedSendTimes:
    """Read the time of the last accepted send of each producer. A missing file holds no time."""
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(saved, dict):
        raise ValueError("expected times by staff ID")
    times = {staff.StaffId(identity): datetime.fromisoformat(str(time)).astimezone(UTC)
             for identity, time in cast(dict[str, object], saved).items()}
    if any(time > now for time in times.values()):
        raise ValueError("a saved time is in the future")
    return times


def save_times(path: Path, times: AcceptedSendTimes) -> None:
    text = json.dumps({identity: time.isoformat() for identity, time in times.items()}, indent=2, sort_keys=True)
    write_text_atomic(path, text + "\n", new_file_mode=0o600)


def run_sender(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, input=MESSAGE, capture_output=True, text=True, check=False,
                          timeout=send_budget.seconds())


def send_wakeup(producer: staff.StaffRow, repeat: timedelta) -> WakeupSend:
    """Send the message to the fixed staff ID, so it reaches the producer in its current session."""
    command = session_send.session_send_argv(
        f"staff:{producer.id}", "--key", SENDER, "--repeat-minutes", f"{repeat / timedelta(minutes=1):g}",
        "--summary", SUMMARY, sender=SENDER, urgent=False)
    try:
        result = run_sender(command)
    except subprocess.TimeoutExpired as error:
        return WakeupSend(WakeupOutcome.FAILED, f"failed: the sender passed its {error.timeout:g} s limit")
    except OSError as error:
        return WakeupSend(WakeupOutcome.FAILED, f"failed: {error}")
    confirmed = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(confirmed, send_result.UnconfirmedSendOutcome):
        reason = " ".join((result.stderr or result.stdout).split())
        return WakeupSend(WakeupOutcome.FAILED, f"failed: exit {result.returncode}: {reason}")
    header = confirmed.header
    return WakeupSend(OUTCOMES.get(header.outcome, WakeupOutcome.FAILED), f"{header.outcome}: {header.detail}")


def is_on_hold(producer: staff.StaffRow) -> bool:
    return isinstance(producer.paused, staff.Paused) or isinstance(producer.exited, staff.Exited)


def wake_producers(path: Path, now: datetime, faults: list[str]) -> None:
    """Send to the due producers that waited longest, up to the share of one run. Add the line of each fault to faults."""
    settings = conf.read("producer_wakeup")
    repeat = timedelta(hours=settings.number("repeat_hours"), minutes=-settings.number("tolerance_minutes"))
    if repeat <= timedelta():
        raise ValueError(f"{settings.source}: tolerance_minutes must be shorter than repeat_hours")
    producers = staff.active(staff.snapshot(), "producer")
    places = math.ceil(len(producers) * settings.number("run_share"))
    try:
        saved = read_times(path, now)
    except (OSError, OverflowError, ValueError) as error:
        # The key of send.py still stops a second message. The next accepted send replaces the file.
        faults.append(f"{path}: {error}. This run uses no saved time.")
        print(faults[-1], flush=True)
        saved = {}
    current = {producer.id for producer in producers}
    times = {identity: time for identity, time in saved.items() if identity in current}
    if times != saved:
        save_times(path, times)
    due = sorted((producer for producer in producers
                  if not is_on_hold(producer) and now - times.get(producer.id, NEVER) >= repeat),
                 key=lambda producer: (times.get(producer.id, NEVER), producer.id))
    if not due:
        print("No producer is due.", flush=True)
    for producer in due:
        if not places:
            break
        wakeup = send_wakeup(producer, repeat)
        line = f"{producer.name}: {wakeup.report}"
        print(line, flush=True)
        if wakeup.outcome in (WakeupOutcome.FAILED, WakeupOutcome.UNCONFIRMED):
            faults.append(line)
        if wakeup.outcome in (WakeupOutcome.ACCEPTED, WakeupOutcome.UNCONFIRMED):
            places -= 1
            times[producer.id] = now
            save_times(path, times)


def send_failure_notice(now: datetime, faults: Sequence[str]) -> None:
    """Tell the holder of message-owner-notices why the run failed. The key permits one notice for each UTC day."""
    text = "\n".join((f"The producer wakeup run of {now:%Y-%m-%d %H:%M} UTC failed.", *faults,
                      f"This command shows the state: `{HEALTH_COMMAND}`",
                      "The reason of a later fault of the same UTC day is only in run.log, until the next run ends."))
    try:
        recipient = duty_alert.recipient(staff.Duty.MESSAGE_OWNER_NOTICES)
        unrouted_alert.send_message(recipient.address, SENDER, recipient.message(text),
                                    timeout=send_budget.seconds(), key=f"{SENDER}-failed:{now:%Y-%m-%d}")
    except (OSError, RuntimeError, conf.Unusable, staff.StaffRefused, subprocess.TimeoutExpired) as error:
        print(f"producer_wakeup: the failure notice is not confirmed: {' '.join(str(error).split())}", file=sys.stderr)


def run(now: datetime) -> int:
    folder = state_folder()
    faults: list[str] = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(folder / "lock", wait=False) as lock:
            if lock is file_lock.LockResult.BUSY:
                print("Another producer wakeup run is active.", flush=True)
                return 0
            wake_producers(folder / "accepted-sends.json", now, faults)
    except (OSError, ValueError, staff.StaffRefused, staff.StaffUnreadable) as error:
        faults.append(f"producer_wakeup: {error}")
        print(faults[-1], file=sys.stderr)
    if not faults:
        return 0
    send_failure_notice(now, faults)
    return 1


if __name__ == "__main__":
    if len(sys.argv) > 1:
        raise SystemExit("usage: producer_wakeup.py")
    raise SystemExit(run(datetime.now(UTC)))
