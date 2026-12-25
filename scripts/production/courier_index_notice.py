"""Send the notice about a cargo-courier index that is not built. `courier_index` starts this program by its path."""
from __future__ import annotations

import sys
from pathlib import Path

from scripts.production import duty_alert, staff, unrouted_alert


def send_notice(key: str, message: str) -> None:
    """Send the notice to the holder of message-owner-notices one time for each key.

    Only send.py accepts a key, so the notice does not go through cargo-courier, which refuses the old index.
    """
    recipient = duty_alert.recipient(staff.Duty.MESSAGE_OWNER_NOTICES)
    unrouted_alert.send_message(recipient.address, Path(__file__).stem, recipient.message(message), key=key)


if __name__ == "__main__":
    send_notice(*sys.argv[1:])
