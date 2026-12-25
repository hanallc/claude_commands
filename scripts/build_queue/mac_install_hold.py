"""The saved hold of the build queue on new Mac work until cargo-berth is installed."""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

MAC_BERTH_INSTALL_PENDING = "Installing cargo-berth on the Mac"
MAC_BERTH_INSTALL_FAILED = "cargo-berth install failed on the Mac"
MAC_BERTH_PENDING_FILE = "mac-berth-pending"


@dataclass(frozen=True)
class MacInstallHold:
    """Hold new Mac work until an install succeeds. The start time and the sent alert stay for the complete hold."""

    reason: str
    since: float
    alert_sent: bool = False

    @property
    def failed(self) -> bool:
        return self.reason.startswith(MAC_BERTH_INSTALL_FAILED + ": ")

    def file_text(self) -> str:
        return json.dumps(asdict(self)) + "\n"


def read_mac_install_hold(path: Path) -> MacInstallHold:
    """Read the saved hold. No hold raises FileNotFoundError. A bad file raises OSError or ValueError."""
    text = path.read_text().strip()
    if not text.startswith("{"):
        # An older queue service saved only one line of text.
        return MacInstallHold(text, path.stat().st_mtime)
    row = cast(dict[str, object], json.loads(text))
    reason, since, alert_sent = row.get("reason"), row.get("since"), row.get("alert_sent")
    if (not isinstance(reason, str) or not isinstance(alert_sent, bool)
            or isinstance(since, bool) or not isinstance(since, (int, float)) or not math.isfinite(since)):
        raise ValueError("the saved Mac install hold is not valid")
    return MacInstallHold(reason, since, alert_sent)


def alerted_install_holds_mac(admission: Path) -> bool:
    """Tell whether the queue holds the Mac for an install and the install alert of this hold was sent."""
    try:
        return read_mac_install_hold(admission / MAC_BERTH_PENDING_FILE).alert_sent
    except (OSError, ValueError):
        return False
