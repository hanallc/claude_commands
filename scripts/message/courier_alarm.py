"""Tell nate one time about a cargo-courier that does not start while mail waits for it.

The release worker of send.py tries each waiting message again and calls `report_fault` after each failed start.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import os
from pathlib import Path
import sys
from typing import cast

from scripts.alerts import switch
from scripts.lib import atomic_file, file_lock, machines
from scripts.lib.display_text import display_field
from scripts.notify import push_texts
from scripts.production import courier_index

# The row "cargo-courier stopped" on the Alerts page (scripts/alerts/registry.py).
COURIER_ALERT = 83
# The time of the first failed start since the last good hand-over.
FAULT = "courier-fault"
# The time of the fault that nate knows. A new fault has another time, so `clear` does not remove this file.
TOLD = "courier-fault.told"
LOCK = "courier-fault.lock"
PUSH_SECONDS = 30
# The phone shows a short text. The queue rows hold the complete reason.
REASON_LENGTH = 120


def clear(folder: Path) -> None:
    """cargo-courier took a message, so the fault ended. The caller has a good result, and a fault here must not change it."""
    try:
        (folder / FAULT).unlink(missing_ok=True)
    except OSError as error:
        print(f"send.py: the end of the cargo-courier fault is not saved: {error}", file=sys.stderr)


def report_fault(folder: Path, now: float, error: Exception, waiting_since: Callable[[], Sequence[float]]) -> None:
    """Send the push when the fault and a waiting message are both old enough. A failed push is sent again at the next call.

    `waiting_since` gives the time of each message that waits for cargo-courier.
    """
    if not switch.allowed(COURIER_ALERT):
        return
    # A second process has nothing to add, and it must not wait for the push of the first one.
    with file_lock.exclusive(folder / LOCK, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        started = _read_time(folder / FAULT)
        if started is None:
            atomic_file.write_text_atomic(folder / FAULT, str(now))
            return
        if now - started < courier_index.DUE_NOTICE_SECONDS or _read_time(folder / TOLD) == started:
            return
        waiting = waiting_since()
        if not waiting or now - min(waiting) < courier_index.DUE_NOTICE_SECONDS:
            return
        rendered = push_texts.render("message.courier_stopped", machine=machines.this_machine(),
                                     waiting="1 message waits" if len(waiting) == 1 else f"{len(waiting)} messages wait",
                                     reason=display_field(_cause(error))[:REASON_LENGTH].rstrip("."))
        if push_texts.send_user_push(rendered, sender=rendered.sender, key=f"courier-stopped:{started}",
                                     send_timeout_s=PUSH_SECONDS):
            atomic_file.write_text_atomic(folder / TOLD, str(started))


def _cause(error: Exception) -> str:
    """The cause without the error number of the system."""
    if isinstance(error, OSError) and error.strerror:
        file = cast("str | bytes | None", error.filename)
        return f"{error.strerror}: {os.fsdecode(file)}" if file else error.strerror
    return str(error)


def _read_time(path: Path) -> float | None:
    """A damaged file counts as no time."""
    try:
        return float(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
