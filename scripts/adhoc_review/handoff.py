"""Move legacy review state after the staff record saves a new session ID."""
from __future__ import annotations

import sys

from scripts.message import review_hold
from scripts.production.staff import StaffRow, StaffSnapshot
from scripts.statusline import adhoc_items


def migrate(owner: StaffRow, previous_session: str, membership: StaffSnapshot) -> None:
    """Move available review state without waiting for its locks."""
    if membership.legacy_review_owner(previous_session) != owner.id:
        return
    try:
        _ = adhoc_items.migrate_count(legacy=adhoc_items.count_file(previous_session),
                                      path=adhoc_items.staff_count_file(owner.id, membership))
    except (OSError, ValueError) as error:
        print(f"staff identity: legacy review count: {error}", file=sys.stderr)
    try:
        _ = review_hold.import_legacy_review(review_hold.BatchRecipientKey(owner.id), previous_session,
                                             release_now=owner.kind != "producer", wait=False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"staff identity: legacy review import: {error}", file=sys.stderr)
