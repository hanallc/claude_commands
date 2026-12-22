"""Store the open review count under the current staff ID."""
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


def counts_folder() -> Path:
    return Path.home() / ".local/state/adhoc_review"


def count_file(identity: str) -> Path:
    if not identity or Path(identity).name != identity or identity.startswith("."):
        raise ValueError("invalid review session ID")
    return counts_folder() / identity


def _session_count_file(session_id: str) -> Path:
    try:
        member = staff.local_by_current_session(session_id)
    except staff.StaffAbsent:
        member = None
    return count_file(session_id if member is None else member.id)


def row(session_id: str) -> str:
    try:
        return read_row(_session_count_file(session_id))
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
    path = _session_count_file(os.environ["CLAUDE_CODE_SESSION_ID"])
    remaining = max(0, int(sys.argv[1]))
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.parent / ".counts.lock"):
        write_text_atomic(path, str(remaining))


if __name__ == "__main__":
    main()
