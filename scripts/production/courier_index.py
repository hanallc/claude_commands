"""Build the index of the staff record for cargo-courier, and report a build that fails again and again.

The staff writer calls `refresh` in the staff lock, so one process at a time uses the state of a failure.
It calls `add_wakes` in the lock and `start_due` after its release. The scan timer calls `refresh_with_notice` in the same lock when
`needs_build` is true, and `send_due_notices`. It starts no wake and no restore.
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
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, boot_identity

COURIER_PROGRAM = "cargo-courier"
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
# A scan waits this long for its notice processes, which systemd stops when the scan ends.
# One send takes about 11 seconds under heavy load.
# The index build, this wait and the group scan together must stay below the scan unit's limit (2 * director_batch_retry_seconds).
NOTICE_WAIT_SECONDS = 20
# Each file in this folder names a mailbox that needs a wake, or a restore of the timers. The file holds its reason:
# the time when it became due and a unique word. Its change time is the time of the last start, and 0 before the first start.
# A scan saves its try of a notice there also: `NOTICE_SENT` after a good send, or the time of a failed one.
COURIER_DUE = "staff.courier.due"
RESTORE = "restore"
# The time without a new start of the same due file.
DUE_PAUSE_SECONDS = 60
# The age of a due file that gets a notice, and the length of each period with one try of a notice that is not sent.
DUE_NOTICE_SECONDS = 600
# The last second that each file system can save.
NOTICE_SENT = 2 ** 31 - 1
# A later reason keeps its file when an earlier start ends with 0.
DUE_SCRIPT = 'due=$1 reason=$2; shift 2; "$@" && [ "$(cat "$due")" = "$reason" ] && rm -f "$due"'
# The boot whose restore was due last.
BOOT_STATE = "staff.courier.boot"
COURIER_LOG = "staff.courier.log"
# Each file in this folder names a mailbox that `mailbox_transfer.py rollback --take-mail` stops, and holds a `MailboxStop`
# and the staff ID of the member.
COURIER_STOPPED = "staff.courier.stopped"
# The names in the state root of cargo-courier. Its source has them in src/mailbox/constants.rs.
MAILBOXES_FOLDER = "mailboxes"
PENDING_FOLDER = "pending"
DELIVERY_FOLDER = "delivery"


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


class MailboxStop(StrEnum):
    """How far `rollback --take-mail` is with one mailbox. The next start of the mailbox needs `TAKEN`, because it removes the
    waiting messages from cargo-courier."""

    STOPPING = "stopping"
    # send.py has the waiting messages.
    TAKEN = "taken"


class CourierAbsent(OSError):
    """This machine has no cargo-courier."""


def find_courier() -> str:
    """Return the path of cargo-courier. A service can have a PATH without the program folders of the home.

    The copy to the Mac uses the same folders after the PATH of the Mac.
    """
    name, home = COURIER_PROGRAM, Path.home()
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
    except OSError as error:
        print(f"cargo-courier has no wake for {', '.join(mailboxes)}: {_one_line(error)}", file=sys.stderr)
        return
    for name in mailboxes:
        try:
            _ = _start_detached(record.with_name(COURIER_LOG), [program, *_due_words(name)])
        except OSError as error:
            print(f"cargo-courier has no wake for {name}: {_one_line(error)}", file=sys.stderr)


def refresh(record: Path) -> None:
    """Give cargo-courier the index of the new record. A failure leaves the staff write complete."""
    _ = refresh_with_notice(record)


def refresh_with_notice(record: Path) -> subprocess.Popen[bytes] | None:
    """Do the work of `refresh`, and return the process of the notice that a failure started.

    The old index names the old record, so cargo-courier refuses it as stale. A private record gets no index.
    """
    if "STAFF_FILE" in os.environ:
        return None
    state = record.with_name(FAULT_STATE)
    fault = _read_fault(state)
    now = time.time()
    if _is_recent(fault.stopped_at, now, COURIER_INDEX_PAUSE_SECONDS):
        return None
    try:
        built = subprocess.run([find_courier(), "staff-index", "build", "--staff", str(record)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                               timeout=COURIER_INDEX_SECONDS, check=False)
        if built.returncode:
            raise OSError(built.stderr or f"exit {built.returncode}")
    except (OSError, subprocess.SubprocessError) as error:
        if isinstance(error, CourierAbsent) and not record.with_name(COURIER_INDEX).exists():
            # A saved failure would keep the scan at work for a machine that does not use cargo-courier.
            _forget_failures(state)
            return None
        text = _one_line(error)
        print(f"staff: no new cargo-courier index: {text}", file=sys.stderr)
        stopped_at = time.time() if isinstance(error, subprocess.TimeoutExpired) else fault.stopped_at
        return _record_failure(record, replace(fault, failures=fault.failures + 1, text=text,
                                               first_at=fault.first_at or now, stopped_at=stopped_at), now)
    _forget_failures(state)
    return None


def needs_build(record: Path) -> bool:
    """True after a failed build, or after a writer that stopped between the record and its index."""
    if record.with_name(FAULT_STATE).exists():
        return True
    index = record.with_name(COURIER_INDEX)
    return index.exists() and index.stat().st_mtime_ns < record.stat().st_mtime_ns


def _mailboxes_folder() -> Path:
    """The folder of all mailboxes of cargo-courier, which ignores a relative path in XDG_STATE_HOME."""
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    return (state if state.is_absolute() else Path.home() / ".local/state") / "cargo-courier" / MAILBOXES_FOLDER


def pending_folder(mailbox: str) -> Path:
    """The folder with one complete file for each message without a confirmed delivery.

    A message that failed or has an uncertain delivery also stays there. The file of a damaged message can stay.
    cargo-courier removes the file after the receipt of the delivery. It writes its temporary files in another folder.
    """
    return _mailboxes_folder() / mailbox / PENDING_FOLDER


def delivery_folder(mailbox: str) -> Path:
    """The folder with claims for direct messages and incomplete deliveries."""
    return _mailboxes_folder() / mailbox / DELIVERY_FOLDER


def has_mailbox(mailbox: str) -> bool:
    """True if cargo-courier made this mailbox. An unreadable folder raises an error."""
    return mailbox in _names_in(_mailboxes_folder())


def save_stop(record: Path, mailbox: str, stop: MailboxStop, member: str) -> None:
    """Save the stop with the staff ID of the member. A later run finds the mailbox when the member has a new conversation."""
    atomic_file.write_text_atomic(record.with_name(COURIER_STOPPED) / mailbox, f"{stop} {member}")


def read_stop(record: Path, mailbox: str) -> MailboxStop | None:
    """Return the saved stop, or None for a mailbox that takes mail. Damaged text counts as a stop that did not end."""
    text = _read_mark(record, mailbox)
    if text is None:
        return None
    return MailboxStop.TAKEN if text.partition(" ")[0] == MailboxStop.TAKEN else MailboxStop.STOPPING


def _read_mark(record: Path, mailbox: str) -> str | None:
    try:
        return (record.with_name(COURIER_STOPPED) / mailbox).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def clear_stop(record: Path, mailbox: str) -> None:
    (record.with_name(COURIER_STOPPED) / mailbox).unlink(missing_ok=True)


def find_stopping(record: Path, member: str) -> list[str]:
    """The mailboxes of the member with a stop that did not end, also those of its former conversations."""
    return sorted(name for name in _names_in(record.with_name(COURIER_STOPPED))
                  if _read_mark(record, name) == f"{MailboxStop.STOPPING} {member}")


def find_taken(record: Path) -> set[str]:
    """The mailboxes whose waiting messages send.py has."""
    return {name for name in _names_in(record.with_name(COURIER_STOPPED)) if read_stop(record, name) is MailboxStop.TAKEN}


def _names_in(folder: Path) -> set[str]:
    try:
        return {name for name in os.listdir(folder) if not atomic_file.is_staging_file_name(name)}
    except FileNotFoundError:
        return set()


def waiting_conversations_without_owner(record: Path, current: Iterable[str]) -> set[str]:
    """Find waiting mail outside the current conversations. Leave each mailbox unchanged."""
    if "STAFF_FILE" in os.environ:
        return set()
    conversations = {name for name in _names_in(_mailboxes_folder()) if name.startswith(("session-", "codex-"))}
    return find_waiting(record, conversations.difference(current))


def find_waiting(record: Path, mailboxes: Iterable[str]) -> set[str]:
    """The mailboxes with a message that waits. A folder that is not readable counts, and the first error gives one line.

    A private record has no mailboxes. The names come from one read, because most members have no mailbox. A mailbox
    whose messages `rollback --take-mail` took does not count.
    """
    if "STAFF_FILE" in os.environ:
        return set()
    try:
        present = _names_in(_mailboxes_folder())
    except OSError as error:
        report_no_start(error)
        return set(mailboxes)
    waiting, errors = set[str](), list[OSError]()
    present = present and present.intersection(mailboxes)
    try:
        present = present and present - find_taken(record)
    except OSError as error:
        errors.append(error)
    for name in present:
        try:
            with os.scandir(pending_folder(name)) as files:
                if any(files):
                    waiting.add(name)
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(error)
            waiting.add(name)
    if errors:
        report_no_start(errors[0])
    return waiting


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

    `mailboxes` are the mailboxes of each member of cargo-courier on this machine. The due file of another mailbox goes away.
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
            if not _has_new_reason(folder / name):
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
    except OSError as error:
        report_no_start(error)
        return
    for name, reason in starts.items():
        try:
            _ = _start_detached(record.with_name(COURIER_LOG),
                                ["/bin/sh", "-c", DUE_SCRIPT, "sh", str(folder / name), reason, program, *_due_words(name)])
        except OSError as error:
            report_no_start(error)


def send_due_notices(record: Path, mailboxes: Sequence[str], deadline: float) -> None:
    """Send the notice of each due file that owes one, and wait for it until the monotonic time `deadline`.

    `mailboxes` are the mailboxes of each member of cargo-courier on this machine. An old file of another mailbox goes away.
    It starts no due file. A failed notice moves the next start of a staff write by one pause at most.
    """
    current = {RESTORE, *mailboxes} if mailboxes else set[str]()
    # A name with a dot is a file that atomic_file has not completed.
    for due in sorted(record.with_name(COURIER_DUE).glob("[!.]*")):
        # An absent file is a start that ended with 0 a moment ago.
        with suppress(FileNotFoundError):
            # An earlier send can take seconds, so each file needs the present time.
            last_start, now = due.stat().st_mtime, time.time()
            try:
                reason = due.read_text(encoding="utf-8")
                since, _ = reason.split()
                is_owed = _owes_notice(last_start, float(since), now)
            except ValueError:
                # A damaged file gets a new reason.
                _ = _add_due(due, now)
                continue
            if not is_owed:
                continue
            if due.name not in current:
                due.unlink()
                continue
            if time.monotonic() >= deadline:
                return
            state = (f"The cause: {_cause(record, last_start, float(since))}\n"
                     + "Its held mail can wait. cargo-courier or a staff write starts it again.")
            is_sent = ends_well(_start_due_notice(record, due.name, since, state), deadline)
            mark = NOTICE_SENT if is_sent else now
            # A staff write can start the file or save a new reason during the send.
            if (due.stat().st_mtime, due.read_text(encoding="utf-8")) == (last_start, reason):
                os.utime(due, (mark, mark))


def ends_well(notice: subprocess.Popen[bytes] | None, deadline: float) -> bool:
    """Wait for a notice process until the monotonic time `deadline`. A process that did not start is a failure."""
    try:
        return notice is not None and notice.wait(max(0.0, deadline - time.monotonic())) == 0
    except subprocess.TimeoutExpired:
        return False


def _owes_notice(last_start: float, since: float, now: float) -> bool:
    """The one rule for the notice of a due file: one try in each period of `DUE_NOTICE_SECONDS` after the first.

    A staff write tries the notice at its first start in a period, and a scan saves its try. A later period tries again,
    because a send can fail. send.py accepts the key of the reason one time.
    """
    return (now - since) // DUE_NOTICE_SECONDS > max(0, (last_start - since) // DUE_NOTICE_SECONDS)


def _cause(record: Path, last_start: float, since: float) -> str:
    try:
        _ = find_courier()
    except OSError as error:
        return _one_line(error)
    if not last_start:
        return "no start was made"
    log = record.with_name(COURIER_LOG)
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.stat().st_mtime > since else []
    except OSError:
        lines = []
    return "no start ended with 0" + (f". The last line of the log is: {lines[-1]}" if lines else "")


def _has_new_reason(due: Path) -> bool:
    """Another writer saves this file before its row, so a caller with an older row list does not know the mailbox."""
    try:
        since, _ = due.read_text(encoding="utf-8").split()
        return _is_recent(float(since), time.time(), DUE_PAUSE_SECONDS)
    except (FileNotFoundError, ValueError):
        return False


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
            notice = _owes_notice(last_start, float(since), now)
        except ValueError:
            # A damaged file gets a new reason.
            reason, since, notice = _add_due(due, now), "", False
        os.utime(due, (now, now))
        # The file of a new reason that is not saved holds an old time.
        if notice and not is_new:
            _ = _start_due_notice(record, name, since,
                                  "Its held mail can wait. Staff writes start it again until it ends with 0.")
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


def _start_due_notice(record: Path, name: str, since: str, state: str) -> subprocess.Popen[bytes] | None:
    subject = "the restore of the timers" if name == RESTORE else f"the wake of the mailbox {name}"
    return _start_notice(record, f"courier-due:{name}:{since}", subject,
                         f"cargo-courier did not complete {subject} in {DUE_NOTICE_SECONDS // 60} minutes. {state}\n"
                         + f"The errors are in {record.with_name(COURIER_LOG)}\n"
                         + f"Run this command by hand: {shlex.join(['cargo-courier', *_due_words(name)])}")


def _start_detached(log: Path, command: list[str]) -> subprocess.Popen[bytes]:
    # A retained stderr pipe would make captured CLI callers wait for the process.
    with log.open("a", encoding="utf-8") as errors:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                                start_new_session=True)


def _is_recent(at: float, now: float, seconds: float) -> bool:
    return 0 <= now - at < seconds


def _forget_failures(state: Path) -> None:
    """Remove the saved failures after a good build. The next good build tries again after an error."""
    try:
        state.unlink(missing_ok=True)
    except OSError as error:
        print(f"staff: the old failure of the cargo-courier index is not removed: {_one_line(error)}", file=sys.stderr)


def _record_failure(record: Path, fault: IndexFault, now: float) -> subprocess.Popen[bytes] | None:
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
        return None
    return _start_index_notice(record, fault) if notice else None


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


def _start_index_notice(record: Path, fault: IndexFault) -> subprocess.Popen[bytes] | None:
    return _start_notice(record, f"courier-index:{fault.first_at}", "the cargo-courier index",
                         f"cargo-courier did not build its index of the staff record {fault.failures} times in sequence. "
                         + f"The last error is: {fault.text}\n"
                         + "cargo-courier refuses the old index, so mail through cargo-courier waits until a build is good.\n"
                         + f"Run this command by hand: cargo-courier staff-index build --staff {record}")


def _start_notice(record: Path, key: str, subject: str, message: str) -> subprocess.Popen[bytes] | None:
    """Send the notice from its own process, so the caller does not wait for it."""
    source = Path(__file__).resolve()
    try:
        # An import of the notice program would make an import cycle with the staff writer.
        return _start_detached(record.with_name(NOTICE_LOG),
                               [str(source.parents[1] / "lib/py"), str(source.with_name(NOTICE_PROGRAM)), key, message])
    except OSError as error:
        print(f"staff: no notice about {subject}: {_one_line(error)}", file=sys.stderr)
        return None


def _one_line(error: Exception) -> str:
    return " ".join(str(error).split())
