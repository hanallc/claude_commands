"""Build the index of the staff record for cargo-courier, and report a build that fails again and again.

The staff writer calls `refresh` in the staff lock, so one process at a time uses the state of a failure.
It calls `add_wakes` in the lock and `start_due` after its release.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, boot_identity, conf

# cargo-courier writes this file beside the staff record. A build of the live record takes less than 0.01 s.
COURIER_INDEX = "staff.index.json"
COURIER_INDEX_SECONDS = 5
# The time without a new build after a build that reached its time limit.
COURIER_INDEX_PAUSE_SECONDS = 60
# The time without a new notice process after the start of one.
NOTICE_PAUSE_SECONDS = 600
FAULT_STATE = "staff.index.fault.json"
NOTICE_PROGRAM = "courier_index_notice.py"
NOTICE_LOG = "staff.index.notice.log"
NOTICE_FAILURES = 2
# Each file in this folder names a mailbox that needs a wake, or a restore of the timers. The file holds its reason:
# the time when it became due and a unique word. Its change time is the time of the last start, and 0 before the first start.
COURIER_DUE = "staff.courier.due"
RESTORE = "restore"
# The time without a new start of the same due file.
DUE_PAUSE_SECONDS = 60
# The age of a due file that gets a notice.
DUE_NOTICE_SECONDS = 600
# A later reason keeps its file when an earlier start ends with 0.
DUE_SCRIPT = 'due=$1 reason=$2; shift 2; "$@" && [ "$(cat "$due")" = "$reason" ] && rm -f "$due"'
# The boot whose restore was due last.
BOOT_STATE = "staff.courier.boot"
COURIER_LOG = "staff.courier.log"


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
        # The search does not use the places for a name with a folder part.
        places = "" if os.path.dirname(name) else " in PATH, ~/.local/bin or ~/.cargo/bin"
        raise CourierAbsent(f"{name} is not found{places}")
    return program


def start_wake(record: Path, mailboxes: Sequence[str]) -> None:
    """Tell cargo-courier about mail in each mailbox. A failed start gives one line, and stops no other start and no caller."""
    try:
        program = find_courier()
    except (OSError, conf.Unusable) as error:
        print(f"cargo-courier has no wake for {', '.join(mailboxes)}: {_one_line(error)}", file=sys.stderr)
        return
    for name in mailboxes:
        try:
            _start_detached(record.with_name(COURIER_LOG), [program, *_due_words(name)])
        except OSError as error:
            print(f"cargo-courier has no wake for {name}: {_one_line(error)}", file=sys.stderr)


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


def add_wakes(record: Path, mailboxes: Iterable[str]) -> None:
    """Save that each mailbox needs a wake, before the write that lets its member take mail."""
    if "STAFF_FILE" in os.environ:
        return
    for name in mailboxes:
        try:
            _ = _add_due(record.with_name(COURIER_DUE) / name, time.time())
        except OSError as error:
            print(f"staff: the wake of {name} is not saved: {_one_line(error)}", file=sys.stderr)


def start_due(record: Path, mailboxes: Iterable[str], mailboxes_to_wake: Iterable[str]) -> None:
    """Start each due file whose last start is not recent, and each mailbox of `mailboxes_to_wake` in any case.

    `mailboxes` are all mailboxes of this machine that cargo-courier owns. The due file of another mailbox goes away.
    No start waits, and no failure is raised.
    """
    if "STAFF_FILE" in os.environ:
        return
    now, folder = time.time(), record.with_name(COURIER_DUE)
    _add_restore(record, now)
    current, new = {RESTORE, *mailboxes}, set(mailboxes_to_wake)
    try:
        # A name with a dot is a file that atomic_file has not completed.
        saved = {name for name in os.listdir(folder) if not name.startswith(".")} if folder.exists() else set[str]()
        for name in saved - current:
            (folder / name).unlink(missing_ok=True)
    except OSError as error:
        report_no_start(error)
        saved = set[str]()
    claims = {name: _claim_start(record, name, now, is_new=name in new) for name in sorted(saved & current | new)}
    starts = {name: reason for name, reason in claims.items() if reason is not None}
    if not starts:
        return
    try:
        program = find_courier()
    except (OSError, conf.Unusable) as error:
        report_no_start(error)
        return
    for name, reason in starts.items():
        try:
            _start_detached(record.with_name(COURIER_LOG),
                            ["/bin/sh", "-c", DUE_SCRIPT, "sh", str(folder / name), reason, program, *_due_words(name)])
        except OSError as error:
            report_no_start(error)


def _claim_start(record: Path, name: str, now: float, *, is_new: bool) -> str | None:
    """Save the time of this start and return its reason, or None for no start. The first late start sends the notice."""
    due = record.with_name(COURIER_DUE) / name
    try:
        if is_new and not due.exists():
            # Another writer can start this reason before the record is written, or remove the file with an older row list.
            _ = _add_due(due, now)
        last_start = due.stat().st_mtime
        if not is_new and _is_recent(last_start, now, DUE_PAUSE_SECONDS):
            return None
        try:
            reason = due.read_text(encoding="utf-8").strip()
            since, _ = reason.split()
            notice = last_start < float(since) + DUE_NOTICE_SECONDS <= now
        except ValueError:
            # A damaged file gets a new reason.
            reason, since, notice = _add_due(due, now), "", False
        os.utime(due, (now, now))
        # The file of a new reason that is not saved holds an old time.
        if notice and not is_new:
            _start_due_notice(record, name, since)
        return reason
    except OSError as error:
        # An absent file is a last start that ended with 0 a moment ago.
        if not is_new and not isinstance(error, FileNotFoundError):
            report_no_start(error)
        return "" if is_new else None


def report_no_start(error: Exception) -> None:
    print(f"staff: cargo-courier is not started: {_one_line(error)}", file=sys.stderr)


def _due_words(name: str) -> list[str]:
    return [RESTORE] if name == RESTORE else ["wake", "--mailbox", name]


def _add_due(due: Path, now: float) -> str:
    """Save a new reason for a start, and return it. It replaces the reason of a file that is still there."""
    reason = f"{now} {os.urandom(8).hex()}"
    atomic_file.write_text_atomic(due, f"{reason}\n")
    os.utime(due, (0, 0))
    return reason


def _add_restore(record: Path, now: float) -> None:
    """A restart of the machine removes the timers of cargo-courier, so each new boot needs a restore."""
    state, due = record.with_name(BOOT_STATE), record.with_name(COURIER_DUE) / RESTORE
    try:
        boot = boot_identity.boot_identity()
    except (OSError, ValueError):
        return
    try:
        if state.exists() and state.read_text(encoding="utf-8", errors="replace") == boot:
            return
        _ = _add_due(due, now)
        atomic_file.write_text_atomic(state, boot)
    except OSError as error:
        report_no_start(error)


def _start_due_notice(record: Path, name: str, since: str) -> None:
    subject = "the restore of the timers" if name == RESTORE else f"the wake of the mailbox {name}"
    _start_notice(record, f"courier-due:{name}:{since}", subject,
                  f"cargo-courier did not complete {subject} in {DUE_NOTICE_SECONDS // 60} minutes. "
                  + "Its held mail can wait. Staff writes start it again until it ends with 0.\n"
                  + f"The errors are in {record.with_name(COURIER_LOG)}\n"
                  + f"Run this command by hand: {shlex.join(['cargo-courier', *_due_words(name)])}")


def _start_detached(log: Path, command: list[str]) -> None:
    # A retained stderr pipe would make captured CLI callers wait for the process.
    with log.open("a", encoding="utf-8") as errors:
        _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                             start_new_session=True)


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
        _start_index_notice(record, fault)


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


def _start_index_notice(record: Path, fault: IndexFault) -> None:
    _start_notice(record, f"courier-index:{fault.first_at}", "the cargo-courier index",
                  f"cargo-courier did not build its index of the staff record {fault.failures} times in sequence. "
                  + f"The last error is: {fault.text}\n"
                  + "cargo-courier refuses the old index, so mail through cargo-courier waits until a build is good.\n"
                  + f"Run this command by hand: cargo-courier staff-index build --staff {record}")


def _start_notice(record: Path, key: str, subject: str, message: str) -> None:
    """Send the notice from its own process, so the caller does not wait for it."""
    source = Path(__file__).resolve()
    try:
        # An import of the notice program would make an import cycle with the staff writer.
        _start_detached(record.with_name(NOTICE_LOG),
                        [str(source.parents[1] / "lib/py"), str(source.with_name(NOTICE_PROGRAM)), key, message])
    except OSError as error:
        print(f"staff: no notice about {subject}: {_one_line(error)}", file=sys.stderr)


def _one_line(error: Exception) -> str:
    return " ".join(str(error).split())
