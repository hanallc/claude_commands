"""The stop record of the Review delivery limit `delivery_tries` (List 1124).

Each send loop that reads `delivery_tries` calls `record` when its last try leaves recipients.
The line goes to the shared limit record, so `limit_stops.py --since` shows it.
"""
from __future__ import annotations

from scripts.lib import limit_stops

DELIVERY_TRIES = limit_stops.ConfigLimit("review_links", "delivery_tries")


def record(tries: int, work: str, left: int) -> None:
    """Record one stop of `work`: `tries` tries ended with `left` recipients not reached."""
    limit_stops.record(DELIVERY_TRIES, tries, work, count=left)
