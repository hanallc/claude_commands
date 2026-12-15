"""Name unit work at its start. Non-unit sessions use their own session ID."""
from __future__ import annotations

import os
import re
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.herdr.pane_env import BERTH_SESSION_ENV

WORK_NAME_FILE = "berth_work_name"
SESSION_ENVIRONMENT = BERTH_SESSION_ENV
_LEGACY_SEPARATOR = ".phase-"
_STAMP = re.compile(r"\.\d{4}-\d{2}-\d{2}\.\d{2}:\d{2}:\d{2}\Z")


def make_work_name(unit: str, start: datetime, used: Collection[str], *,
                   legacy_session: str = "", work_id: str = "") -> str:
    """Return the first free name in the work group."""
    if legacy_session:
        if not work_id:
            raise ValueError("A legacy work name needs a work ID.")
        name = legacy_work_name(legacy_session, work_id)
        suffix = 2
        while name in used:
            name = legacy_work_name(legacy_session, f"{work_id}-{suffix}")
            suffix += 1
        return name
    if not unit or start.utcoffset() is None:
        raise ValueError("A work name needs a unit and a start time with a time zone.")
    second = start.astimezone(timezone.utc).replace(microsecond=0)
    while True:
        name = f"{unit}.{second:%Y-%m-%d.%H:%M:%S}"
        if name not in used:
            return name
        second += timedelta(seconds=1)


def read_work_name(directory: Path) -> str:
    """Read the exact stored name, or an empty string before work starts."""
    path = directory / WORK_NAME_FILE
    try:
        name = path.read_text(encoding="utf-8").removesuffix("\n")
    except FileNotFoundError:
        return ""
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in name):
        raise ValueError(f"{path}: invalid cargo-berth work name")
    return name


def has_start_time(name: str) -> bool:
    """Distinguish names that use the UTC start time from legacy names."""
    return _STAMP.search(name) is not None


def legacy_session_id(name: str) -> str:
    """Read the session part of an old work name."""
    if has_start_time(name):
        return ""
    session, separator, work_id = name.partition(_LEGACY_SEPARATOR)
    return session if not separator or work_id else ""


def legacy_work_name(session: str, directory_name: str) -> str:
    """Make the old form of the work name."""
    require_native_session(session)
    return f"{session}{_LEGACY_SEPARATOR}{directory_name}" if session else ""


def require_native_session(session: str) -> None:
    """Reject a legacy work name in a native session variable."""
    if _LEGACY_SEPARATOR in session:
        variable = next((key for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")
                         if os.environ.get(key) == session), "CLAUDE_CODE_SESSION_ID")
        base = session.split(_LEGACY_SEPARATOR, 1)[0]
        held = f"session id {session} already holds a {_LEGACY_SEPARATOR!r} suffix"
        raise ValueError(f"{held}, and each command adds the phase suffix itself; unset {variable}, "
                         + f"or set it to the director's id {base}")
