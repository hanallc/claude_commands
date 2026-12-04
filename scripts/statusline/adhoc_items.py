"""Store the adhoc review count under the fixed staff ID.

An unstaffed session uses its session ID. The first read moves a legacy count
to the staff ID. If both files exist, the count under the staff ID takes precedence.
The count lives in ~/.local/state/adhoc_review. A zero count removes the file.
The session history lets a read find a legacy count after a handoff.
It also directs writes from a previous session to the staff ID.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
from pathlib import Path
from typing import cast

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff


COUNT_LOCK = ".counts.lock"


def count_file(identity: str) -> Path:
    if not identity or Path(identity).name != identity or identity.startswith("."):
        raise ValueError("invalid review session ID")
    return Path.home() / ".local/state/adhoc_review" / identity


def session_history_file() -> Path:
    return Path.home() / ".local/state/adhoc_review_sessions.json"


def read_session_history() -> dict[str, str]:
    """Read the fixed staff ID for each previous session ID."""
    try:
        saved = cast(object, json.loads(session_history_file().read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(saved, dict):
        raise ValueError("The review session history must be an object.")
    entries = cast(dict[str, object], saved)
    return {session: owner for session, owner in entries.items() if isinstance(owner, str)}


def record_review_session(owner: staff.StaffRow) -> None:
    """Keep the old session ID readable after the staff record changes."""
    if owner.current_session == owner.id:
        return
    path = session_history_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        history = read_session_history()
        if history.get(owner.current_session) != owner.id:
            _ = history.pop(owner.current_session, None)
            history[owner.current_session] = owner.id
            write_text_atomic(path, json.dumps(history), new_file_mode=0o600)


def legacy_count_files(path: Path, session_id: str = "") -> tuple[Path, ...]:
    """List the current and previous session paths in read order."""
    try:
        history = read_session_history()
    except (OSError, ValueError):
        history = {}
    previous = (session for session in reversed(history) if history[session] == path.name)
    return tuple(count_file(session) for session in dict.fromkeys((session_id, *previous))
                 if session and session != path.name)


def migrate_count(*, legacy: Path, path: Path) -> None:
    """Move the legacy count under the same lock that protects count updates."""
    if legacy == path or not legacy.exists():
        return
    with file_lock.exclusive(path.parent / COUNT_LOCK):
        if path.exists():
            legacy.unlink(missing_ok=True)
        else:
            try:
                _ = legacy.replace(path)
            except FileNotFoundError:
                pass


def _staff_count_file(session_id: str) -> Path:
    path = count_file(session_id)
    try:
        member = staff.local_by_current_session(session_id)
    except staff.StaffAbsent:
        return path
    if member is not None:
        return count_file(member.id)
    try:
        former_owner = read_session_history().get(session_id)
    except (OSError, ValueError):
        return path
    if former_owner is not None:
        record = staff.local_snapshot()
        if record.by_id(staff.StaffId(session_id)) is None and record.by_id(staff.StaffId(former_owner)) is not None:
            return count_file(former_owner)
    return path


def row(session_id: str) -> str:
    try:
        path = _staff_count_file(session_id)
        return read_count(path, legacy_count_files(path, session_id))
    except (OSError, ValueError, staff.StaffRefused):
        return ""


def read_count(path: Path, legacy_files: tuple[Path, ...]) -> str:
    """Migrate the count if possible. Read the old file if migration fails."""
    for legacy in legacy_files:
        try:
            migrate_count(legacy=legacy, path=path)
        except OSError:
            try:
                return _read_count_file(path)
            except FileNotFoundError:
                try:
                    return _read_count_file(legacy)
                except FileNotFoundError:
                    continue
    return _read_count_file(path)


def read_row(path: Path) -> str:
    """Read the count and use a prior session file when necessary."""
    try:
        return _read_count_file(path)
    except FileNotFoundError:
        return read_count(path, legacy_count_files(path))


def _read_count_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdecimal():
        raise ValueError("The adhoc count must be a whole number.")
    return format_count(int(text))


def format_count(remaining: int) -> str:
    if remaining <= 0:
        return ""
    return f"{remaining} adhoc item" + ("s" if remaining != 1 else "")


def main() -> None:
    session = os.environ["CLAUDE_CODE_SESSION_ID"]
    path = _staff_count_file(session)
    remaining = int(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.parent / COUNT_LOCK):
        if remaining > 0:
            write_text_atomic(path, str(remaining))
        for legacy in legacy_count_files(path, session):
            legacy.unlink(missing_ok=True)
        if remaining <= 0:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
