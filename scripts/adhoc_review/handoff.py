"""Move legacy review state after the staff record saves a new session ID."""
from __future__ import annotations

import sys

from scripts.message import review_hold
from scripts.production.staff import StaffRow, StaffSnapshot
from scripts.statusline import adhoc_items


def migrate(owner: StaffRow, membership: StaffSnapshot) -> None:
    """Move available review state without waiting for its locks."""
    try:
        path, sources = adhoc_items.member_count_paths(owner, membership)
        for source in sources:
            _ = adhoc_items.migrate_count(legacy=source, path=path)
    except (OSError, ValueError) as error:
        print(f"staff identity: legacy review count: {error}", file=sys.stderr)
    try:
        _ = review_hold.import_legacy_review(review_hold.BatchRecipientKey(owner.id),
                                             *membership.review_session_ids(owner), membership=membership,
                                             release_now=owner.kind != "producer", wait=False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"staff identity: legacy review import: {error}", file=sys.stderr)
