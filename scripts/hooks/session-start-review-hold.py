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

from scripts.production.development_roles import base_kind
from scripts.hooks import review_hold_delivery
from scripts.message import review_hold
from scripts.production import staff


def previous_session_for_clear(payload: dict[str, object], record: staff.StaffSnapshot, session: str) -> str:
    if payload.get("source") != "clear" or payload.get("native_family") == "codex":
        return ""
    from scripts.hooks import staff_session_identity

    try:
        handoff = staff_session_identity.prove(payload, os.environ)
    except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound):
        return ""
    if handoff.old_id == handoff.new_id or handoff.new_id != session:
        return ""
    before = record.by_current_session(handoff.old_id)
    after = record.by_current_session(session)
    if before is not None and after is not None and before.id != after.id:
        return ""
    return handoff.old_id


def main() -> None:
    payload = cast(dict[str, object], json.load(sys.stdin))
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return
    try:
        if staff.needs_courier_scan():
            review_hold.arm_director_group_retry()
        else:
            review_hold.arm_director_group_scan()
    except OSError as error:
        print(f"director group: {error}", file=sys.stderr)
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    row = record.by_current_session(session)
    if payload.get("source") == "resume" and payload.get("native_family") != "codex" and row is not None:
        staff.recover_after_restart(row)
    if payload.get("source") != "compact" and row is not None and base_kind(row.kind) in ("unit", "showrunner"):
        scan = review_hold.scan_director_batches()
        try:
            if scan.unreadable or scan.directory_error is not None or scan.conversations_for(row.id, session):
                review_hold.start_director_batch_release(row.id)
        except OSError as error:
            print(f"director group: {error}", file=sys.stderr)
    previous = previous_session_for_clear(payload, record, session)
    member = row or (record.by_current_session(previous) if previous else None)
    if previous and member is not None:
        _ = review_hold.remember_legacy_hold_owner(member.id, previous)
    key = review_hold_delivery.key_in(record, member.current_session if member is not None else session)
    if isinstance(key, review_hold.BatchRecipientKey):
        review_hold.deliver_at_session_start(key, session=session, previous_session=previous)
    elif previous:
        keys = review_hold.direct_review_keys(session, member, previous_session=previous)
        if any(review_hold.has_saved_review(key) for key in keys):
            review_hold.start_legacy_review_release(session, previous_session=previous)
    else:
        review_hold_delivery.release_saved_review(record, session)


if __name__ == "__main__":
    try:
        main()
    except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
        print(f"producer batch: {error}", file=sys.stderr)
