"""Build the index of the staff record for cargo-courier, and report a build that fails again and again.

The staff writer calls `refresh` in the staff lock, so one process at a time uses the state of a failure.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, conf

# cargo-courier writes this file beside the staff record. A build of the live record takes less than 0.01 s.
COURIER_INDEX = "staff.index.json"
COURIER_INDEX_SECONDS = 5
# The time without a new build after a build that reached its time limit.
COURIER_INDEX_PAUSE_SECONDS = 60
# The time without a new notice process after the start of one.
NOTICE_PAUSE_SECONDS = 600
FAULT_STATE = "staff.index.fault.json"
NOTICE_LOG = "staff.index.notice.log"
NOTICE_FAILURES = 2


@dataclass(frozen=True)
class IndexFault:
    """The failures in sequence since the last good build. A time of zero is long ago, so it stops nothing."""

    failures: int = 0
    text: str = ""
    # The time of the first failure names the series.
    first_at: float = 0.0
    # The time of the last start of the notice process.
    notice_at: float = 0.0
    # The time of the last build that reached the time limit.
    stopped_at: float = 0.0


class CourierAbsent(OSError):
    """This machine has no cargo-courier."""


def courier_program() -> str:
    return conf.read("send").value("courier.program", str, default="cargo-courier")


def find_courier() -> str:
    """Return the path of cargo-courier. A service can have a PATH without the program folders of the home.

    The copy to the Mac uses the same folders after the PATH of the Mac.
    """
    name, home = courier_program(), Path.home()
    program = shutil.which(name, path=os.pathsep.join(
        (*os.get_exec_path(), str(home / ".local/bin"), str(home / ".cargo/bin"))))
    if program is None:
        raise CourierAbsent(f"{name} is not found")
    return program


def refresh(record: Path) -> None:
    """Give cargo-courier the index of the new record. A failure leaves the staff write complete.

    The old index names the old record, so cargo-courier refuses it as stale. A private record gets no index.
    """
    if "STAFF_FILE" in os.environ:
        return
    state = record.with_name(FAULT_STATE)
    fault = _read_fault(state)
    now = time.time()
    if _is_recent(fault.stopped_at, now, COURIER_INDEX_PAUSE_SECONDS):
        return
    try:
        built = subprocess.run([find_courier(), "staff-index", "build", "--staff", str(record)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                               timeout=COURIER_INDEX_SECONDS, check=False)
        if built.returncode:
            raise OSError(built.stderr or f"exit {built.returncode}")
    except (OSError, conf.Unusable, subprocess.SubprocessError) as error:
        if isinstance(error, CourierAbsent) and not record.with_name(COURIER_INDEX).exists():
            return
        text = _one_line(error)
        print(f"staff: no new cargo-courier index: {text}", file=sys.stderr)
        stopped_at = time.time() if isinstance(error, subprocess.TimeoutExpired) else fault.stopped_at
        _record_failure(record, replace(fault, failures=fault.failures + 1, text=text, first_at=fault.first_at or now,
                                        stopped_at=stopped_at), now)
    else:
        _forget_failures(state)


def _is_recent(at: float, now: float, seconds: float) -> bool:
    return 0 <= now - at < seconds


def _forget_failures(state: Path) -> None:
    """Remove the saved failures after a good build. The next good build tries again after an error."""
    try:
        state.unlink(missing_ok=True)
    except OSError as error:
        print(f"staff: the old failure of the cargo-courier index is not removed: {_one_line(error)}", file=sys.stderr)


def _record_failure(record: Path, fault: IndexFault, now: float) -> None:
    """Save the failure, then start the notice from the second failure on.

    A later failure starts the notice again, because a send can fail. send.py accepts the key of the series one time.
    """
    notice = fault.failures >= NOTICE_FAILURES and not _is_recent(fault.notice_at, now, NOTICE_PAUSE_SECONDS)
    if notice:
        fault = replace(fault, notice_at=now)
    try:
        atomic_file.write_text_atomic(record.with_name(FAULT_STATE), json.dumps(asdict(fault)) + "\n")
    except OSError as error:
        print(f"staff: the failure of the cargo-courier index is not saved: {_one_line(error)}", file=sys.stderr)
        return
    if notice:
        _start_notice(record, fault)


def _read_fault(state: Path) -> IndexFault:
    """Read the saved failure. A file that is not readable counts as no failure."""
    try:
        saved = cast(object, json.loads(state.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return IndexFault()
    match saved:
        case {"failures": int() as failures, "text": str() as text, "first_at": int() | float() as first_at,
              "notice_at": int() | float() as notice_at, "stopped_at": int() | float() as stopped_at}:
            return IndexFault(failures, text, first_at, notice_at, stopped_at)
        case _:
            return IndexFault()


def _start_notice(record: Path, fault: IndexFault) -> None:
    """Send the notice from its own process, because the staff lock is held here."""
    message = (f"cargo-courier did not build its index of the staff record {fault.failures} times in sequence. "
               + f"The last error is: {fault.text}\n"
               + "cargo-courier refuses the old index, so mail through cargo-courier waits until a build is good.\n"
               + f"Run this command by hand: cargo-courier staff-index build --staff {record}")
    try:
        # A retained stderr pipe would make captured CLI callers wait for the send.
        with record.with_name(NOTICE_LOG).open("a", encoding="utf-8") as errors:
            _ = subprocess.Popen(
                [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve()),
                 f"courier-index:{fault.first_at}", message],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True,
            )
    except OSError as error:
        print(f"staff: no notice about the cargo-courier index: {_one_line(error)}", file=sys.stderr)


def send_notice(key: str, message: str) -> None:
    """Send the notice to the holder of message-owner-notices one time for each key.

    Only send.py accepts a key, so the notice does not go through cargo-courier, which refuses the old index.
    """
    from scripts.production import duty_alert, staff
    from scripts.production.unrouted_alert import send_message

    recipient = duty_alert.recipient(staff.Duty.MESSAGE_OWNER_NOTICES)
    send_message(recipient.address, Path(__file__).stem, recipient.message(message), key=key)


def _one_line(error: Exception) -> str:
    return " ".join(str(error).split())


if __name__ == "__main__":
    send_notice(*sys.argv[1:])
