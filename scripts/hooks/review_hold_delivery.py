"""Find a producer or showrunner batch from its current session."""
from __future__ import annotations

from dataclasses import replace
from enum import Enum

from scripts.message import review_hold
from scripts.production import staff


class NoProducerBatchKey(Enum):
    UNLISTED = "no current producer or showrunner"


def key_in(record: staff.StaffSnapshot, session: str) -> review_hold.BatchRecipientKey | NoProducerBatchKey:
    owner = record.review_session_owner(session)
    row = None if owner is None else record.rows_by_id.get(owner)
    if (row is None or isinstance(review_hold.batch_wait(row.kind), review_hold.NoBatchWait)
            or isinstance(row.retirement, staff.RetiredProducer)):
        return NoProducerBatchKey.UNLISTED
    return review_hold.BatchRecipientKey(str(row.id))


def migrate_legacy_review(record: staff.StaffSnapshot, session: str, *,
                          previous_session: str = "") -> None:
    """Import saved review messages before the hook updates the batch."""
    owner = record.review_session_owner(session)
    if owner is None and previous_session:
        owner = record.review_session_owner(previous_session)
    row = None if owner is None else record.rows_by_id.get(owner)
    key = review_hold.BatchRecipientKey(session if row is None else row.id)
    producer = row is not None and row.kind == "producer"
    history = () if row is None else record.review_session_ids(row)
    sources = tuple(staff.StaffId(source) for source in (session, previous_session) if source)
    if previous_session:
        # The clear proof supplies the link before the local staff record has it.
        unrecorded = {source: ((0, staff.StaffId(key.value)),) for source in sources
                      if record.review_session_owner(source) is None}
        record = replace(record, review_sessions={**record.review_sessions, **unrecorded})
    if review_hold.import_legacy_review(key, *history, *sources, membership=record, release_now=not producer):
        review_hold.start_legacy_review_release(session)
