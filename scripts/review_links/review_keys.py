"""Read change review keys and identify delivery attempts."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

CHANGE_LIST_PREFIX = "change-review - "
CHANGE_ROW = re.compile(r"^\| C(\d+) \|", re.MULTILINE)
REVIEW_DELIVERY_KEY_PREFIX = "review:"
REVIEW_ASK_LEAD = "From the user (via Review), Ask question: "


def is_review_ask(key: str, text: str) -> bool:
    """Identify a Review Ask message by its delivery key and first words."""
    return key.startswith(REVIEW_DELIVERY_KEY_PREFIX) and " ".join(text.split()).startswith(REVIEW_ASK_LEAD)


def split_row_key(key: str) -> tuple[str, str] | None:
    """Read the owner and row from a change review key."""
    owner, separator, row = key.rpartition("/")
    if not separator or not owner or "/" in owner or not CHANGE_ROW.fullmatch(f"| {row} |"):
        return None
    return owner, row


def review_delivery_key(source: Path, row: str, attempt: str, *, purpose: str = "message") -> str:
    """Identify one send across retries and server restarts."""
    identity = json.dumps((str(source.resolve()), row, attempt, purpose))
    return REVIEW_DELIVERY_KEY_PREFIX + hashlib.sha256(identity.encode()).hexdigest()
