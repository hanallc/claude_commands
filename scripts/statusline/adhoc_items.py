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

import os
import sys
from pathlib import Path
from time import time_ns

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff


COUNT_LOCK = ".counts.lock"


def count_file(identity: str) -> Path:
    if not identity or Path(identity).name != identity or identity.startswith("."):
        raise ValueError("invalid review session ID")
    return Path.home() / ".local/state/adhoc_review" / identity


def count_paths(session: str, record: staff.StaffSnapshot) -> tuple[Path, tuple[Path, ...]]:
    """Return the count path and the legacy paths in read order."""
    identity = record.review_session_owner(session)
    member = None if identity is None else record.rows_by_id.get(identity)
    if member is not None:
        return member_count_paths(member, record)
    path = count_file(session)
    return (path if identity is None else _unassigned_path(path)), ()


def _unassigned_path(path: Path) -> Path:
    return path.with_name(f".session-{path.name}")


def _written_at(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return time_ns()


def member_count_paths(member: staff.StaffRow, record: staff.StaffSnapshot) -> tuple[Path, tuple[Path, ...]]:
    path = staff_count_file(member.id, record)
    sources: list[Path] = []
    for session in record.review_session_ids(member):
        raw = count_file(session)
        unassigned = _unassigned_path(raw)
        written = _written_at(unassigned)
        # An unassigned count belongs to the first admission after its write.
        claim = next((start for start, _ in record.review_sessions.get(session, ()) if start >= written), None)
        if claim is not None and record.review_session_owner(session, claim) == member.id:
            sources.append(unassigned)
        if raw != path and record.review_session_owner(session, _written_at(raw)) == member.id:
            sources.append(raw)
    return path, tuple(sources)


def staff_count_file(identity: staff.StaffId, record: staff.StaffSnapshot) -> Path:
    path = count_file(identity)
    if record.review_session_owner(identity, 0) not in (None, identity):
        return path.with_name(f".staff-{identity}")
    return path


def migrate_count(*, legacy: Path, path: Path) -> bool:
    """Move the legacy count if the count lock is free."""
    if legacy == path or not legacy.exists():
        return True
    with file_lock.exclusive(path.parent / COUNT_LOCK, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return False
        if path.exists():
            legacy.unlink(missing_ok=True)
        else:
            try:
                _ = legacy.replace(path)
            except FileNotFoundError:
                pass
    return True


def _local_count_paths(session: str) -> tuple[Path, tuple[Path, ...]]:
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    return count_paths(session, record)


def row(session_id: str) -> str:
    try:
        return read_count(*_local_count_paths(session_id))
    except (OSError, ValueError, staff.StaffRefused):
        return ""


def read_count(path: Path, legacy_files: tuple[Path, ...]) -> str:
    """Migrate the count if possible. Read the old file if migration fails."""
    for legacy in legacy_files:
        try:
            if migrate_count(legacy=legacy, path=path):
                continue
        except OSError:
            pass
        try:
            return read_row(path)
        except FileNotFoundError:
            try:
                return read_row(legacy)
            except FileNotFoundError:
                continue
    return read_row(path)


def read_row(path: Path) -> str:
    """Read a count from one file."""
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdecimal():
        raise ValueError("The adhoc count must be a whole number.")
    return format_count(int(text))


def format_count(remaining: int) -> str:
    if remaining <= 0:
        return ""
    return f"{remaining} adhoc item" + ("s" if remaining != 1 else "")


def main() -> None:
    path, legacy_files = _local_count_paths(os.environ["CLAUDE_CODE_SESSION_ID"])
    remaining = int(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.parent / COUNT_LOCK):
        if remaining > 0:
            write_text_atomic(path, str(remaining))
        for legacy in legacy_files:
            legacy.unlink(missing_ok=True)
        if remaining <= 0:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
