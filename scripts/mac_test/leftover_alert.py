"""Send one alert when a Mac cleanup leaves processes that did not end, so a person ends them."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, file_lock
from scripts.production import duty_alert, staff
from scripts.production.unrouted_alert import send_message

# The Mac leftovers row on the Alerts page (scripts/alerts/registry.py).
MAC_LEFTOVERS_ALERT = 71
# The producer chose the unrouted-alerts duty until nate names a Mac duty (List 546, finding 4).
DUTY = staff.Duty.UNROUTED_ALERTS
STATE_NAME = "leftover-alert.json"


def notify(folder: Path, host: str, lines: tuple[str, ...], timeout: float) -> None:
    """Send one alert for each new set of unended leftovers on a host. A fault is printed, never raised.

    The send stops at the caller's time limit, so a claim release keeps its deadline.
    """
    if not lines or not switch.allowed(MAC_LEFTOVERS_ALERT):
        return
    if timeout <= 0:
        print("mac_test leftover alert: no time is left to send the alert", file=sys.stderr, flush=True)
        return
    try:
        _notify(folder, host, lines, timeout)
    except (OSError, RuntimeError, subprocess.SubprocessError, conf.Unusable, staff.StaffRefused) as error:
        print("mac_test leftover alert: " + " ".join(str(error).splitlines()), file=sys.stderr, flush=True)


def _notify(folder: Path, host: str, lines: tuple[str, ...], timeout: float) -> None:
    # The key holds the PIDs only: a repeated check of the same processes sends no second alert.
    pids = sorted(line.split()[1] for line in lines if len(line.split()) > 1)
    key = hashlib.sha256(json.dumps([host, pids]).encode()).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / STATE_NAME
    with file_lock.exclusive(folder / (STATE_NAME + ".lock"), wait=False) as result:
        if result is file_lock.LockResult.BUSY:
            return
        try:
            saved = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            saved = ""
        if saved == key:
            return
        message = "\n".join((f"Mac leftovers on {host}: the run cleanup did not end these processes.",
                              "A process with no run token gets no signal, because it can be a command of nate.",
                              "A process with the run token did not end after TERM and KILL.",
                              "Check each one, and end it by hand.", *lines))
        with conf.diagnostics(report=False):
            recipient = duty_alert.recipient(DUTY)
        send_message(recipient.address, Path(__file__).stem, recipient.message(message), timeout=timeout)
        atomic_file.write_text_atomic(path, key + "\n")
