"""Send one alert per GitHub sign-in refusal on this machine."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

from scripts.lib import machines
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result, session_send
from scripts.production import duty_alert, staff


_STATE_NAME = "github-sign-in-refused"


def _send(machine: str, notice_id: UUID) -> bool:
    target = duty_alert.recipient(staff.Duty.UNROUTED_ALERTS)
    message = f"GitHub sign-in on {machine} is refused (HTTP 401): the stored gh token no longer works."
    command = session_send.send_argv(
        "--to", target.address, "--from", "buildlog ci",
        "--key", f"github-sign-in:{machine}:{notice_id}", "--once-per-key",
        "--text", target.message(message), urgent=False,
    )
    sent = subprocess.run(command, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
                          timeout=send_budget.seconds())
    outcome = send_result.send_outcome(sent.returncode, sent.stdout)
    return (isinstance(outcome, send_result.ConfirmedSendOutcome)
            and outcome.header.outcome in ("sent", "kept", "skipped", "queued"))


def refused(directory: Path) -> None:
    """Keep the same delivery key until GitHub accepts the credentials."""
    path = directory / _STATE_NAME
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with exclusive(path.with_suffix(".lock"), wait=False) as access:
            if access is LockResult.BUSY:
                return
            try:
                saved = path.read_text(encoding="ascii")
            except FileNotFoundError:
                saved = str(uuid4())
                write_text_atomic(path, saved, new_file_mode=0o600)
            if saved == "sent":
                return
            if _send(machines.this_machine(), UUID(saved)):
                write_text_atomic(path, "sent")
                return
    except (OSError, ValueError, subprocess.SubprocessError, StopIteration):
        pass
    print("buildlog ci: GitHub sign-in alert remains pending", file=sys.stderr)


def accepted(directory: Path) -> None:
    path = directory / _STATE_NAME
    try:
        if not path.exists():
            return
        with exclusive(path.with_suffix(".lock")):
            path.unlink(missing_ok=True)
    except OSError:
        print("buildlog ci: cannot clear the GitHub sign-in alert", file=sys.stderr)
