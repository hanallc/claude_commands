"""Keep one alert history for each open List notice and recipient."""
from __future__ import annotations

import hashlib
import json
import secrets
import sys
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
            return Group(group, session, stops, Accepted(fields["accepted"]))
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
    for path in folder.iterdir() if folder.exists() else ():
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


def apply(key: str, person: staff.StaffId, members: staff.StaffSnapshot,
          failure: change_page.DeliveryFailure | None,
          alert: Callable[[change_page.DeliveryFailure, int, str], bool], *, evidence: StopEvidence = NO_STOP) -> tuple[bool, int]:
    """Save the group before the send. A retry uses the same alert key."""
    path = review_link.review_root() / FOLDER / filename(key, person)
    if failure is None:
        path.unlink(missing_ok=True)
        return False, 0
    current = read(path)
    row = members.by_id(person)
    session = str(row.current_session) if row else current.session
    group = current
    if change_page.retry_requested() or current.session != session:
        group = Group(secrets.token_hex(16), session)
    fact = Accepted.FAILURE
    if isinstance(failure, change_page.UnconfirmedDelivery):
        stops = group.stops
        if failure.stopped:
            stops = stops + 1 if evidence.path is DeliveryPath.NONE else 0
        elif failure.held or failure.not_arrived:
            stops = 0
        group = replace(group, stops=stops)
        if evidence.sender_alerted or not stops or stops < send.delivery_copy_limit() or group.accepted != Accepted.NONE:
            if group != current and (path.exists() or stops):
                group.save(path)
            return False, stops
        fact = Accepted.STOP
        failure = change_page.DeliveryFailure(person, "The List timer stopped the send.")
    elif group.accepted == Accepted.FAILURE:
        return True, 0
    else:
        group = replace(group, stops=0)
    group.save(path)
    if alert(failure, group.stops or 1, f"{group.group}:{person}:{fact}"):
        replace(group, accepted=fact).save(path)
        return True, group.stops
    return False, group.stops
