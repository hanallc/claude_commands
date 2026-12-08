#!/usr/bin/env python3
"""Release saved messages when a session starts."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
from typing import cast

from scripts.hooks import review_hold_delivery
from scripts.message import review_hold
from scripts.production import staff


def main() -> None:
    payload = cast(dict[str, object], json.load(sys.stdin))
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return
    try:
        review_hold.arm_director_group_scan()
    except OSError as error:
        print(f"director group: {error}", file=sys.stderr)
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    row = record.by_current_session(session)
    if payload.get("source") != "compact" and row is not None and row.kind in ("unit", "showrunner"):
        scan = review_hold.scan_director_batches()
        try:
            if scan.unreadable or scan.directory_error is not None or scan.conversations_for(row.id, session):
                review_hold.start_director_batch_release(row.id)
        except OSError as error:
            print(f"director group: {error}", file=sys.stderr)
    review_hold.sweep_legacy_reviews(lambda: record)
    previous_session = ""
    if payload.get("source") == "clear" and payload.get("native_family") != "codex":
        from scripts.hooks import staff_session_identity

        try:
            handoff = staff_session_identity.prove(payload, os.environ)
            if handoff.old_id != handoff.new_id:
                previous_session = str(handoff.old_id)
        except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound):
            pass
    review_hold_delivery.migrate_legacy_review(record, session, previous_session=previous_session)
    key = review_hold_delivery.key_in(record, session)
    if isinstance(key, review_hold_delivery.NoProducerBatchKey) and previous_session:
        key = review_hold_delivery.key_in(record, previous_session)
    if isinstance(key, review_hold.BatchRecipientKey):
        review_hold.deliver_at_session_start(key)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"producer batch: {error}", file=sys.stderr)
