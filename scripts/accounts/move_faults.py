"""Tell the holder of the move-faults duty about a role-group move that did not run or did not complete."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass

from scripts.alerts import switch
from scripts.lib import conf
from scripts.message import send_budget, send_result
from scripts.production import duty_alert, staff, unrouted_alert
from scripts.whoami import quota_alert

# The Move fault row on the Alerts page (scripts/alerts/registry.py).
MOVE_FAULT_ALERT = 82
_ACCEPTED = ("sent", "queued", "kept", "skipped", "replaced")


@dataclass(frozen=True)
class MoveFault:
    """The known facts of one fault. An empty field is not known, and the text leaves it out."""

    happened: str
    cause: str
    action: str
    group: str = ""
    accounts_to_leave: tuple[str, ...] = ()
    next_account: str = ""
    sessions: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        facts = (
            ("Group", self.group),
            ("Account to leave", ", ".join(self.accounts_to_leave)),
            ("Next account", self.next_account),
            ("Sessions", f"{len(self.sessions)}: {', '.join(self.sessions)}" if self.sessions else ""),
            ("Cause", self.cause),
            ("Action", self.action),
        )
        return "\n".join((f"Move fault: {self.happened}", *(f"{name}: {value}" for name, value in facts if value)))


def _report(problem: str, error: Exception) -> None:
    print(f"accounts: {problem}: {' '.join(str(error).splitlines())}", file=sys.stderr)


def _recipient() -> duty_alert.Recipient | None:
    """The holder of the duty. With a test role set, a holder that is not test staff gets no message."""
    recipient = duty_alert.recipient(staff.Duty.MOVE_FAULTS)
    test_role = quota_alert.quota_test_role()
    if test_role and not quota_alert.may_receive(staff.snapshot().by_id(recipient.staff_id), test_role):
        return None
    return recipient


def receiver() -> str:
    """The address that gets the alert. It is empty when the alert is off or nobody may get it."""
    if not switch.allowed(MOVE_FAULT_ALERT):
        return ""
    try:
        recipient = _recipient()
        return recipient.address if recipient is not None else ""
    except (OSError, RuntimeError, ValueError) as error:
        _report("could not find the receiver of move faults", error)
        return ""


def send(fault: MoveFault, key: str) -> bool:
    """Send one urgent message. Return False when the caller must try again.

    An alert that is switched off, or that nobody may get, counts as sent.
    """
    if not switch.allowed(MOVE_FAULT_ALERT):
        return True
    try:
        recipient = _recipient()
        if recipient is None:
            return True
        repeat = conf.read("accounts").whole("move.alert_repeat_minutes")
        outcome, error = unrouted_alert.message_outcome(
            recipient.address, "accounts", recipient.message(fault.text),
            "--key", key, "--repeat-minutes", str(repeat), "--urgent", timeout=send_budget.seconds())
        if isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome in _ACCEPTED:
            return True
        raise RuntimeError(error)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        _report("could not send the move fault", error)
        return False
