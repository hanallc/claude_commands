"""Send admission alerts and format source refusals."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Protocol

from scripts.mac_test import command_capture
from scripts.build_queue.admission_state import SourceAlert
from scripts.accounts import outage_alerts
from scripts.alerts import switch
from scripts.buildlog import repository, store
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import duty_alert, staff



class AdmissionSenderContext(Protocol):
    """The launch gate and lock that apply while the service sends an alert."""

    @property
    def launch_gate(self) -> command_capture.CaptureLaunchGate: ...

    @property
    def active(self) -> threading.Lock: ...


ALERT_SEND: ContextVar[AdmissionSenderContext | None] = ContextVar("admission_alert_send", default=None)


def run_admission_sender(command: list[str], *, message: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run the sender and its transport in one process group."""
    sender = ALERT_SEND.get()
    controller = command_capture.CommandCapture(launch_gate=sender.launch_gate if sender is not None else None)
    with tempfile.TemporaryFile() as source, controller.own_captures():
        _ = source.write(message.encode())
        _ = source.seek(0)
        with sender.active if sender is not None else nullcontext():
            try:
                result = controller.capture(command, command_capture.CommandTimeLimit(timeout), stdin=source.fileno(),
                                            environment={**os.environ, "SEND_REPEAT_NOTICE_JOB": "1"})
            except command_capture.CaptureStopped as error:
                raise OSError("The service is closing.") from error
    if isinstance(result, command_capture.CommandTimedOut):
        raise subprocess.TimeoutExpired(command, timeout)
    if isinstance(result, command_capture.CommandCouldNotStart):
        raise OSError("The alert sender could not start.")
    return subprocess.CompletedProcess(command, result.status, result.stdout, result.stderr)


def send_admission_alert(recipient: str, message: str, *, once_key: str = "", urgent: bool = False,
                         program: bool = False) -> bool:
    """Send an alert outside the admission pass; an urgent alert is a due-time send (List 2760)."""
    from scripts.message import send_budget, send_result
    from scripts.message.session_send import session_send_argv

    try:
        settings = conf.read("lint")
        command = session_send_argv(recipient, sender="build-admission", lint_settings=settings, once_key=once_key, urgent=urgent)
        if program:
            command.append("--program")
        result = run_admission_sender(command, message=message,
                                      timeout=send_budget.seconds(settings.number("sweep_sender_timeout_seconds")))
        if result.returncode in (send_result.EXIT["sent"], send_result.EXIT["queued"]):
            return True
        print(f"memory admission: alert to {recipient} failed: {result.stderr.strip()}", file=sys.stderr)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"memory admission: alert to {recipient} failed: {error}", file=sys.stderr)
    return False


SOURCE_ALERT = 59


def deliver_source_refusal(alert: SourceAlert, *, send: Callable[[str, str], bool],
                           now: Callable[[], float] = time.time) -> bool:
    """Claim and send the source alert. A switched-off alert counts as delivered."""
    if not switch.allowed(SOURCE_ALERT):
        return True
    try:
        claimed = outage_alerts.claim(alert.key)
        if isinstance(claimed, outage_alerts.AlertClaim):
            try:
                recipient = duty_alert.recipient(staff.Duty.BUILD_QUEUE_ALERTS)
                if not send(recipient.address, recipient.message(source_refusal_delivery_message(alert.message))):
                    return False
                outage_alerts.delivered(claimed, sent_at=now())
                return True
            finally:
                outage_alerts.release(claimed)
        return isinstance(claimed, outage_alerts.AlertDelivered)
    except (OSError, ValueError) as error:
        print(f"memory admission: source refusal alert failed: {error}", file=sys.stderr)
        return False


def start_source_refusal_alert(alert: SourceAlert) -> None:
    """Send a Mac source alert from outside the feed loop."""
    try:
        threading.Thread(target=partial(deliver_source_refusal, send=send_admission_alert), args=(alert,),
                         name="admission-source-refusal", daemon=True).start()
    except RuntimeError as error:
        print(f"memory admission: cannot start source refusal alert: {error}", file=sys.stderr)


@dataclass(frozen=True)
class SourceLocation:
    repository: str
    folder: str

    @property
    def alert_prefix(self) -> str:
        return source_alert_prefix(self.folder)

    def alert_key(self, given: str, program: str) -> str:
        cause = json.dumps((given, program))
        return self.alert_prefix + hashlib.sha256(cause.encode()).hexdigest()


def source_alert_prefix(folder: str) -> str:
    location = json.dumps(os.path.normpath(folder) if folder else "")
    return "source-refused:" + hashlib.sha256(location.encode()).hexdigest() + ":"


def source_refusal_message(source: SourceLocation, *, observed_at: float, machine: str,
                           command: str, process: str, parent: str) -> str:
    at = datetime.fromtimestamp(observed_at, user_zone()).strftime("%H:%M %Z")
    return ("Build queue refused a run with no named source.\n"
            f"Time: {at}. Machine: {machine}.\n"
            "Given: not resolved.\n"
            f"Repository: {source.repository}. Folder: {source.folder}.\n"
            f"Command: {command}.\nProcess: {process}. Parent: {parent}.\n"
            "Later refusals of this cause send no message until a run from this folder starts with a named source.")


def source_refusal_delivery_message(message: str) -> str:
    """Fill a missing repository name on the alert sender."""
    match = re.search(r"(?m)^Repository: (.*?)\. Folder: (.*)\.$", message)
    if match is None:
        return message
    name, folder = match[1], match[2]
    if name and name != store.UNKNOWN_IDENTITY and not Path(name).is_absolute():
        return message
    if folder:
        try:
            name = repository.repo_name(folder) or store.UNKNOWN_IDENTITY
        except (OSError, RuntimeError, ValueError):
            name = store.UNKNOWN_IDENTITY
    return message[:match.start(1)] + (name or store.UNKNOWN_IDENTITY) + message[match.end(1):]


def source_program(argv0: str) -> str:
    """Show only a program name."""
    name = Path(argv0).name
    return name if re.fullmatch(r"[\w.+-]+", name) else "unavailable"


def source_command_text(args: tuple[str, ...] | str) -> str:
    """Show only the program name."""
    if isinstance(args, str):
        return source_observed_program(args)
    return source_program(args[0]) if args else "unavailable"


def source_observed_program(command: str) -> str:
    """Read only the program name from a process command."""
    try:
        return source_program(shlex.split(command)[0])
    except (IndexError, ValueError):
        return "unavailable"
