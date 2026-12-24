"""The stop record of the Review delivery limit `delivery_tries` (List 1124).

Review records the first failure for each delivery key and recipient. Only send.py counts relay attempts.
The line goes to the shared limit record, so `limit_stops.py --since` shows it.
"""
from __future__ import annotations

import threading

from scripts.lib import limit_stops
from scripts.production import staff

DELIVERY_TRIES = limit_stops.ConfigLimit("review_links", "delivery_tries")


def record(tries: int, work: str, left: int) -> None:
    """Record one stop of `work`: `tries` tries ended with `left` recipients not reached."""
    limit_stops.record(DELIVERY_TRIES, tries, work, count=left)


_failed_deliveries: set[tuple[str, staff.StaffId]] = set()
_failure_lock = threading.Lock()


def record_failure(key: str, recipient: staff.StaffId) -> None:
    """Record one line for this delivery until the recipient has it. A repeat writes no line."""
    pair = key, recipient
    with _failure_lock:
        if pair in _failed_deliveries:
            return
        _failed_deliveries.add(pair)
    record(1, f"Review delivery {key}", 1)


def record_delivered(key: str, recipient: staff.StaffId) -> None:
    """Let a later failure of this delivery write a new line."""
    with _failure_lock:
        _failed_deliveries.discard((key, recipient))
