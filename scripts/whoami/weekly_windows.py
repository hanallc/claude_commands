"""Read saved weekly windows without loading the account tools."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import TypedDict, cast


class StoredWindow(TypedDict):
    # Percent of the window left.
    left: float
    # When the window resets, ISO 8601 with an offset. Empty when no window is open.
    resets: str
    # When this was read, ISO 8601 with an offset.
    at: str


def store_file() -> Path:
    return Path.home() / ".local" / "state" / "agent-notes" / "usage.json"


def decode_window(value: object) -> StoredWindow | None:
    if not isinstance(value, dict):
        return None
    held = cast(dict[str, object], value)
    left, resets, at = held.get("left"), held.get("resets"), held.get("at")
    if isinstance(left, bool) or not isinstance(left, (int, float)) or not isinstance(resets, str) or not isinstance(at, str):
        return None
    return StoredWindow(left=float(left), resets=resets, at=at)


def saved_document(path: Path) -> dict[str, object]:
    try:
        decoded = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], decoded) if isinstance(decoded, dict) else {}


def saved_weekly_windows() -> list[StoredWindow]:
    """Read the weekly windows without loading the account tools."""
    return [window for login, value in saved_document(store_file()).items()
            if login != "_directory_logins" and isinstance(value, dict)
            if (window := decode_window(cast(dict[str, object], value).get("weekly"))) is not None]


def reset_time(window: StoredWindow) -> datetime | None:
    """Return the reset time only if it includes a time zone."""
    try:
        reset = datetime.fromisoformat(window["resets"])
    except ValueError:
        return None
    return reset if reset.tzinfo is not None else None


def weekly_reset_passed(window: StoredWindow, after: float, now: float) -> bool:
    """Compare a saved reset with two times in epoch seconds."""
    reset = reset_time(window)
    return reset is not None and after < reset.timestamp() <= now
