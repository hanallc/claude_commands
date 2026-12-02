"""Find a producer or showrunner batch from its current session."""
from __future__ import annotations

from enum import Enum

from scripts.message import review_hold
from scripts.production import staff


class NoProducerBatchKey(Enum):
    UNLISTED = "no current producer or showrunner"


def key_in(record: staff.StaffSnapshot, session: str) -> review_hold.BatchRecipientKey | NoProducerBatchKey:
    row = record.by_current_session(session)
    if (row is None or isinstance(review_hold.batch_wait(row.kind), review_hold.NoBatchWait)
            or isinstance(row.retirement, staff.RetiredProducer)):
        return NoProducerBatchKey.UNLISTED
    return review_hold.BatchRecipientKey(str(row.id))


def migrate_legacy_review(record: staff.StaffSnapshot, session: str, *,
                          previous_session: str = "") -> None:
    """Import saved review messages before the hook updates the batch."""
    row = record.by_current_session(session)
    if row is None and previous_session:
        row = record.by_current_session(previous_session)
    key = review_hold.BatchRecipientKey(session if row is None else str(row.id))
    producer = row is not None and row.kind == "producer"
    if previous_session:
        _ = review_hold.import_legacy_review(key, previous_session, release_now=not producer)
    if review_hold.import_legacy_review(key, session, release_now=not producer):
        review_hold.start_legacy_review_release(session)
