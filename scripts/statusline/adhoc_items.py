"""Store the adhoc review count under the fixed staff ID.

An unstaffed session uses its session ID. The first read moves a legacy count
to the staff ID. If both files exist, the count under the staff ID takes precedence.
The count lives in ~/.local/state/adhoc_review. A zero count removes the file.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import sys
from pathlib import Path

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff


COUNT_LOCK = ".counts.lock"


def count_file(identity: str) -> Path:
    if not identity or Path(identity).name != identity or identity.startswith("."):
        raise ValueError("invalid review session ID")
    return Path.home() / ".local/state/adhoc_review" / identity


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


def _session_count_files(session_id: str) -> tuple[Path, Path]:
    legacy = count_file(session_id)
    try:
        member = staff.local_by_current_session(session_id)
    except staff.StaffAbsent:
        member = None
    path = legacy if member is None else count_file(str(member.id))
    return legacy, path


def row(session_id: str) -> str:
    try:
        legacy, path = _session_count_files(session_id)
        migrate_count(legacy=legacy, path=path)
        return read_row(path)
    except (OSError, ValueError, staff.StaffRefused):
        return ""


def read_row(path: Path) -> str:
    """Read the count and report any read error to the caller."""
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdecimal():
        raise ValueError("The adhoc count must be a whole number.")
    return format_count(int(text))


def format_count(remaining: int) -> str:
    if remaining <= 0:
        return ""
    return f"{remaining} adhoc item" + ("s" if remaining != 1 else "")


def main() -> None:
    legacy, path = _session_count_files(os.environ["CLAUDE_CODE_SESSION_ID"])
    remaining = int(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.parent / COUNT_LOCK):
        if remaining > 0:
            write_text_atomic(path, str(remaining))
        if legacy != path:
            legacy.unlink(missing_ok=True)
        if remaining <= 0:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
