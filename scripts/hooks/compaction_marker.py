"""Share the compaction marker location and session id rule."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Literal, TypeGuard, TypedDict, cast


SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class CompactionStart(TypedDict):
    session_id: str
    family: Literal["claude", "codex"]
    started_at: str


def marker_folder() -> Path:
    return Path.home() / ".local/state/compaction"


def _claude_marker(value: object, session_id: str) -> TypeGuard[CompactionStart]:
    if not isinstance(value, dict):
        return False
    fields = cast(dict[str, object], value)
    return (fields.get("session_id") == session_id and fields.get("family") == "claude"
            and isinstance(fields.get("started_at"), str))


def claude_compaction_started_after(session_id: str, launch: datetime) -> bool:
    """Check this Claude session's marker without waiting for the writer."""
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        return False
    try:
        path = marker_folder() / f"{session_id}.json"
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not _claude_marker(value, session_id):
            return False
        started = datetime.fromisoformat(value["started_at"])
        return started.tzinfo is not None and started > launch
    except (OSError, ValueError, RecursionError, OverflowError):
        return False


def clear(session_id: str) -> None:
    """Delete one session's marker without a lock or a directory scan."""
    if SESSION_ID_PATTERN.fullmatch(session_id):
        (marker_folder() / f"{session_id}.json").unlink(missing_ok=True)
