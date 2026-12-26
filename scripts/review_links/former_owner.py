"""Read if a List notice reached an owner who left the staff."""
from __future__ import annotations

from scripts.message import send
from scripts.production import staff, unrouted_alert


def former_owner_received(key: str, person: staff.StaffId) -> bool:
    """A receipt can arrive after the recipient leaves the staff."""
    timer = unrouted_alert.timer_round.get()
    try:
        if timer and not unrouted_alert.retry_requested():
            return timer.former.arrived(key, person)
        return send.review_arrived(send.saved_review_receipts(send.read_key_states(require_readable=True), key, person))
    except (OSError, ValueError, RuntimeError):
        return False
