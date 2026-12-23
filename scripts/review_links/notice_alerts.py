"""Keep one alert history for each open List notice and recipient."""
from __future__ import annotations

import hashlib
import json
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_text_atomic
from scripts.message import review_hold, send
from scripts.message.send_result import HandoffWait
from scripts.production import staff, unrouted_alert
from scripts.review_links import change_page, review_link

FOLDER = "notice-alerts"
SENDER_LOCK_SECONDS = 2


class Accepted(StrEnum):
    NONE = "none"
    STOP = "stop"
    FAILURE = "failure"


@dataclass(frozen=True)
class Group:
    group: str
    session: str
    stops: int = 0
    accepted: Accepted = Accepted.NONE
    # This group or an earlier one also marked the alert of the sender.
    marks_sender: bool = False

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(asdict(self)))


def filename(key: str, person: str) -> str:
    return hashlib.sha256(f"{key}\0{person}".encode()).hexdigest() + ".json"


def read(path: Path) -> Group:
    try:
        fields = cast(dict[str, object], json.loads(path.read_text()))
        group, session, stops = fields["group"], fields["session"], fields["stops"]
        if isinstance(group, str) and group and isinstance(session, str) and type(stops) is int and stops >= 0:
            return Group(group, session, stops, Accepted(fields["accepted"]), fields.get("marks_sender") is True)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return Group(secrets.token_hex(16), "")


def former_owner_received(key: str, person: staff.StaffId) -> bool:
    """A receipt can arrive after the recipient leaves the staff."""
    timer = unrouted_alert.timer_round.get()
    try:
        if timer and not change_page.retry_requested():
            return timer.former.arrived(key, person)
        return send.review_arrived(send.saved_review_receipts(send.read_key_states(require_readable=True), key, person))
    except (OSError, ValueError, RuntimeError):
        return False


_reported: set[Path] = set()


def report_unreadable(path: Path) -> None:
    if path not in _reported:
        _reported.add(path)
        print(f"List receipt check could not use {path}", file=sys.stderr)


def active_rows() -> list[send.QueuedMessage]:
    """Read each queue once while the caller holds the message lock."""
    folder = send.STATE / "queue"
    rows: list[send.QueuedMessage] = []
    try:
        paths = tuple(folder.iterdir())
    except FileNotFoundError:
        return rows
    except OSError:
        report_unreadable(folder)
        return rows
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        try:
            for row in send.queue_rows_without_claims(path):
                if not isinstance(row, send.ReadableQueueRow):
                    report_unreadable(path)
                elif send.active_kept(row.message):
                    rows.append(row.message)
        except (OSError, ValueError):
            report_unreadable(path)
    return rows


class DeliveryPath(StrEnum):
    NONE = "none"
    PAUSE = "pause"
    QUEUE = "queue"
    GROUP = "group"


@dataclass(frozen=True)
class StopEvidence:
    path: DeliveryPath = DeliveryPath.NONE
    sender_alerted: bool = False
    reserved: bool = False


NO_STOP = StopEvidence()


def stop_evidence(key: str, person: staff.StaffId, session: str, states: send.KeyStates,
                  rows: list[send.QueuedMessage]) -> StopEvidence:
    state = states.get(key, {"last": {}})
    slots = (person, f"staff:{person}", f"session:{session}")
    notices = state.get("review_notices", {})
    alerted = any(send.accepted_in_state(states, "kept-handoff:" + notices[slot])
                  for slot in slots if notices.get(slot))
    for slot in slots:
        stamp = state["last"].get(slot)
        if stamp and send.accepted_wait(state, slot, stamp) is HandoffWait.RESUME:
            return StopEvidence(DeliveryPath.PAUSE, alerted)
    if any(send.review_row_matches(entry, key, slot, slots[2], notices.get(slot, ""))
           for entry in rows for slot in slots):
        return StopEvidence(DeliveryPath.QUEUE, alerted)
    batches = (review_hold.BatchRecipientKey(person), review_hold.BatchRecipientKey.director(session))
    if any(review_hold.producer_key_is_saved(batch, key) for batch in batches):
        return StopEvidence(DeliveryPath.GROUP, alerted)
    reserved = any(send.review_copies(key, slot, states=states) for slot in slots[:2])
    return StopEvidence(DeliveryPath.NONE, alerted, reserved)


# One change at a time reads and saves a group and the mark of its sender. No send runs under this lock.
_changes = threading.Lock()


def set_sender_alert(key: str, person: staff.StaffId, *, accepted: bool) -> bool:
    """Share the stop alert with the sender. The next check tries again if the message lock is busy."""
    try:
        with review_hold.limit_message_wait(time.monotonic() + SENDER_LOCK_SECONDS):
            send.set_list_alert(key, person, accepted=accepted)
        return True
    except (OSError, ValueError, RuntimeError) as error:
        print(f"List alert for {person} is not in the message state: {error}", file=sys.stderr)
        return False


def apply(key: str, person: staff.StaffId, members: staff.StaffSnapshot,
          failure: change_page.DeliveryFailure | None,
          alert: Callable[[change_page.DeliveryFailure, int, str], bool], *, evidence: StopEvidence = NO_STOP) -> tuple[bool, int]:
    """Save the group before the send. A retry and a call at the same time use the same alert key."""
    path = review_link.review_root() / FOLDER / filename(key, person)
    if failure is None:
        with _changes:
            path.unlink(missing_ok=True)
        return False, 0
    row = members.by_id(person)
    unconfirmed = isinstance(failure, change_page.UnconfirmedDelivery)
    stopped = isinstance(failure, change_page.UnconfirmedDelivery) and failure.stopped
    with _changes:
        current = read(path)
        session = str(row.current_session) if row else current.session
        group = current
        if change_page.retry_requested() or current.session != session:
            group = Group(secrets.token_hex(16), session, marks_sender=current.marks_sender)
        stops = group.stops
        if stopped:
            stops = stops + 1 if evidence.path is DeliveryPath.NONE else 0
        elif not isinstance(failure, change_page.UnconfirmedDelivery) or failure.held or failure.not_arrived:
            stops = 0
        reported = not unconfirmed and group.accepted is Accepted.FAILURE
        due = not reported and (not unconfirmed or not evidence.sender_alerted and stops > 0
                                and stops >= send.delivery_copy_limit() and group.accepted is Accepted.NONE)
        if not reported:
            group = replace(group, stops=stops)
        if due or group != current and not reported and (path.exists() or stops):
            group.save(path)
        if group.marks_sender and group.accepted is Accepted.NONE:
            # The mark is from an earlier group. The next check tries again until the mark is gone.
            if set_sender_alert(key, person, accepted=False):
                group = replace(group, marks_sender=False)
                group.save(path)
        elif stopped and group.accepted is Accepted.STOP and not evidence.sender_alerted:
            replace(group, marks_sender=True).save(path)
            _ = set_sender_alert(key, person, accepted=True)
    if not due:
        return reported, 0 if reported else stops
    fact = Accepted.STOP if unconfirmed else Accepted.FAILURE
    if unconfirmed:
        failure = change_page.DeliveryFailure(person, "The List timer stopped the send.")
    if not alert(failure, stops or 1, f"{group.group}:{person}:{fact}"):
        return False, stops
    with _changes:
        latest = read(path)
        if latest.group == group.group:
            stop = fact is Accepted.STOP
            replace(latest, accepted=Accepted.FAILURE if latest.accepted is Accepted.FAILURE else fact,
                    marks_sender=stop or latest.marks_sender).save(path)
            if stop:
                _ = set_sender_alert(key, person, accepted=True)
    return True, stops
