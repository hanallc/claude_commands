"""Keep the details of the opened List items, so that the page can show an item without a wait for its next read."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from scripts.production import list_records, record_store, staff
from scripts.review_links import form_nonce
from scripts.review_links.sequence_unlinks import HeldSequenceUnlinks

# A detail that takes longer gets a line in the server log.
SLOW_DETAIL_SECONDS = 1.0


class DetailSource(StrEnum):
    KEPT_COPY = "kept copy"
    KEPT_RECORDS = "kept records"
    DISK = "disk"
    STILL_READING = "still reading"


@dataclass(frozen=True)
class MissingItem:
    """The List has no item with this key."""


@dataclass(frozen=True)
class ItemDetail:
    """One rendered detail and the facts that decide if a page can show it later."""
    _body: bytes
    _forms: form_nonce.PageForms
    source: DetailSource
    item_stamp: record_store.FileStamp
    linked: bool
    held_unlinks: HeldSequenceUnlinks

    def body(self) -> bytes:
        """Give new form values to each reader, so that two saves from two devices never count as one save."""
        return self._forms.renew(self._body)

    def revision(self) -> str:
        """Identify the text of the detail. The form values do not change it."""
        return sha256(self._forms.without_values(self._body)).hexdigest()

    def shows_saves(self, key: str, started: float, saved_at: float, held_unlinks: HeldSequenceUnlinks) -> bool:
        """Check that this detail has each save of the user. Another change can be absent."""
        if self.held_unlinks != held_unlinks:
            return False
        return started >= saved_at or (not self.linked and self.item_stamp == item_stamp(key))


def item_stamp(key: str) -> record_store.FileStamp:
    keeper, _, identity = key.partition("/")
    return record_store.file_stamp(list_records.item_store(staff.StaffId(keeper)).path(identity))


def report_slow(key: str, seconds: float, source: DetailSource) -> None:
    if seconds > SLOW_DETAIL_SECONDS:
        print(f"review-links Studio detail {key}: {seconds:.1f} s, {source}", file=sys.stderr)
