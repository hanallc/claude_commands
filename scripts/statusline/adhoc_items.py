"""Store the open review count under the current staff ID."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import sys
from pathlib import Path

from scripts.adhoc_review.legacy import count_file as count_file
from scripts.adhoc_review.legacy import migrate_count, read_count_value
from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff


def count_paths(session_id: str, member: staff.StaffRow | None) -> tuple[Path, Path]:
    legacy = count_file(session_id)
    return (legacy if member is None else count_file(member.id)), legacy


def _session_count_paths(session_id: str) -> tuple[Path, Path]:
    try:
        member = staff.local_by_current_session(session_id)
    except staff.StaffAbsent:
        member = None
    return count_paths(session_id, member)


def row(session_id: str) -> str:
    from scripts.message import review_hold

    try:
        path, legacy = _session_count_paths(session_id)
        _ = review_hold.sweep_legacy_reviews(staff.local_snapshot, count_path=path)
        return read_count(path, legacy)
    except (OSError, ValueError, staff.StaffRefused):
        return ""


def read_row(path: Path) -> str:
    """Read the count and report any read error to the caller."""
    return format_count(read_count_value(path))


def read_count(path: Path, legacy: Path) -> str:
    """Read the staff count after moving any legacy count."""
    migrate_count(legacy, path)
    return read_row(path)


def format_count(remaining: int) -> str:
    if remaining <= 0:
        return ""
    return f"{remaining} adhoc item" + ("s" if remaining != 1 else "")


def main() -> None:
    path, _ = _session_count_paths(os.environ["CLAUDE_CODE_SESSION_ID"])
    remaining = max(0, int(sys.argv[1]))
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.parent / ".counts.lock"):
        write_text_atomic(path, str(remaining))


if __name__ == "__main__":
    main()
