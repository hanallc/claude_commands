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


def release_saved_review(record: staff.StaffSnapshot, session: str) -> None:
    keys = review_hold.direct_review_keys(session, record.by_current_session(session))
    if any(review_hold.has_saved_review(key) for key in keys):
        review_hold.start_legacy_review_release(session)
