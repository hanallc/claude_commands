"""Keep one accepted alert for each unrouted row and reason."""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from scripts.message.waiting_notice import TimerRound

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, file_lock, operation_deadline
from scripts.message import send_result, session_send
from scripts.production import duty_alert, staff


def send_message(recipient: str, sender: str, message: str, *, timeout: float | None = None, key: str = "") -> None:
    """Accept delivered messages and messages kept in the sender's queue. An explicit time limit raises TimeoutExpired.

    With a key, send.py sends the message once for that key, and a skip means an earlier send was accepted.
    """
    options = ("--key", key, "--once-per-key") if key else ()
    outcome, error = message_outcome(recipient, sender, message, *options, timeout=timeout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        match outcome.header.outcome:
            case "sent" | "queued" | "kept":
                return
            case "skipped" if key:
                return
            case "retry":
                raise RuntimeError(f"RETRY: {outcome.header.detail}")
            case "skipped" | "replaced" | "failed" | "refused" | "held" | "pending" | "closed" | "absent":
                pass
    raise RuntimeError(error)


class TimerSendStopped(send_result.UnconfirmedSendOutcome):
    """The time limit of a List send stopped the command before it returned a result."""


_list_send = ContextVar("list_send", default=False)
timer_round: ContextVar[TimerRound | None] = ContextVar("timer_round", default=None)
_saved_status: ContextVar[dict[str, bool]] = ContextVar("saved_status", default={})
_retry_words = ContextVar("retry_words", default=False)


def retry_requested() -> bool:
    return _retry_words.get()


@contextmanager
def retry_saved_words() -> Generator[None]:
    token = _retry_words.set(True)
    try:
        yield
    finally:
        _retry_words.reset(token)


@contextmanager
def saved_list_status(people: tuple[staff.StaffId, ...], failed: tuple[staff.StaffId, ...]) -> Generator[None]:
    token = _saved_status.set({person: person in failed for person in people})
    try:
        yield
    finally:
        _saved_status.reset(token)


def status_unchanged(person: str, reason: str) -> bool:
    return _saved_status.get().get(person) == bool(reason)


@contextmanager
def limited_list_sends() -> Generator[None]:
    """The timer and the page use the same limit for each List send."""
    token = _list_send.set(True)
    try:
        yield
    finally:
        _list_send.reset(token)


@contextmanager
def list_timer_sends(evidence: TimerRound | None = None) -> Generator[None]:
    active = timer_round.set(evidence)
    try:
        with limited_list_sends():
            yield
    finally:
        timer_round.reset(active)


def message_outcome(recipient: str, sender: str, message: str, *options: str, timeout: float | None = None
                    ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
    """Only a List send supplies a limit when the caller omits one."""
    urgent = options[-1:] == ("--urgent",)
    arguments = options[:-1] if urgent else options
    limit = timeout
    if limit is None:
        remaining = operation_deadline.remaining()
        if _list_send.get():
            settings = conf.read("send")
            remaining = min(remaining, settings.number("delivery_timeout") + settings.number("caller_margin_seconds"))
        limit = None if math.isinf(remaining) else remaining
    try:
        result = session_send.send_words(message, "--to", recipient, "--from", sender, *arguments, urgent=urgent,
                                         timeout=limit, environment=session_send.notice_environment())
    except subprocess.TimeoutExpired:
        if timeout is not None or not _list_send.get():
            raise
        return TimerSendStopped(), "The sender did not confirm delivery before the time limit."
    error = (result.stderr or result.stdout).strip() or "message delivery failed"
    if result.returncode == send_result.EXIT["refused"] and not result.stdout.strip():
        # send.py refuses a usage or roster fault on stderr alone, before transport.
        return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("refused", error, "")), error
    return send_result.send_outcome(result.returncode, result.stdout), error


# The Unrouted review row on the Alerts page (scripts/alerts/registry.py).
UNROUTED_ALERT = 42


class ConfiguredDuty(Enum):
    """The review_links.conf setting that names the duty for an alert."""

    UNROUTED_ALERT_RECIPIENT = "unrouted_alert_recipient"


def notify(root: Path, listing: str, row: dict[str, str], reason: str, candidates: tuple[str, ...], *,
           still_unrouted: Callable[[], bool | staff.StaffSnapshot], instruction: str = "",
           duty: staff.Duty | ConfiguredDuty = ConfiguredDuty.UNROUTED_ALERT_RECIPIENT) -> None:
    """Try one alert without waiting for another render's lock. A switched-off alert sends nothing."""
    if not switch.allowed(UNROUTED_ALERT):
        return
    try:
        _notify(root, listing, row, reason, candidates, still_unrouted, instruction, duty)
    except (OSError, RuntimeError, subprocess.SubprocessError, conf.Unusable) as error:
        print("review-links unrouted alert: " + " ".join(str(error).splitlines()), file=sys.stderr)


def _notify(root: Path, listing: str, row: dict[str, str], reason: str, candidates: tuple[str, ...],
            still_unrouted: Callable[[], bool | staff.StaffSnapshot], instruction: str,
            duty: staff.Duty | ConfiguredDuty) -> None:
    key = hashlib.sha256(json.dumps([listing, row["#"], reason]).encode()).hexdigest()
    folder = root / ".review-link-unrouted"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (key + ".json")
    with file_lock.exclusive(folder / (key + ".lock"), wait=False) as result:
        if result is file_lock.LockResult.BUSY:
            return
        saved: dict[str, object]
        try:
            value = cast(object, json.loads(path.read_text(encoding="utf-8")))
            saved = cast(dict[str, object], value) if isinstance(value, dict) else {}
        except (FileNotFoundError, ValueError):
            saved = {}
        if saved.get("sent") is True:
            return
        settings = conf.read("review_links")
        pause = settings.origin("unrouted_alert_retry_seconds", float)
        if isinstance(pause, conf.UnavailableValue):
            raise conf.Unusable(pause.reason)
        now = time.time()
        last = saved.get("last_try")
        if isinstance(last, (int, float)) and now - last < pause.value:
            return
        route = still_unrouted()
        if route is False:
            return
        atomic_file.write_text_atomic(path, json.dumps({"last_try": now, "sent": False}) + "\n")
        message = "\n".join(("Change review routing needs attention", f"List: {listing}", f"Row: {row['#']}",
                              f"Change: {row.get('Change', '')}", f"Reason: {reason}",
                              "Candidates: " + ", ".join(candidates)))
        if instruction:
            message += "\n" + instruction
        record = route if isinstance(route, staff.StaffSnapshot) else None
        with conf.diagnostics(report=False):
            recipient = (duty_alert.configured(settings, duty.value, record) if isinstance(duty, ConfiguredDuty)
                         else duty_alert.recipient(duty, record))
        send_message(recipient.address, Path(__file__).stem, recipient.message(message))
        atomic_file.write_text_atomic(path, json.dumps({"last_try": now, "sent": True}) + "\n")
