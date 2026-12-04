"""Run a migration once for a legacy review file."""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic


READ_ERRORS = (OSError, ValueError, OverflowError, TypeError, KeyError, AttributeError, RecursionError)


def review_root() -> Path:
    return Path.home() / ".local/state/adhoc_review"


def count_file(identity: str) -> Path:
    if not identity or Path(identity).name != identity or identity.startswith("."):
        raise ValueError("invalid review session ID")
    return review_root() / identity


def read_count_value(path: Path) -> int:
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdecimal():
        raise ValueError("The adhoc count must be a whole number.")
    return int(text)


def migrate_count(source: Path, target: Path) -> None:
    def move() -> None:
        try:
            written = source.stat().st_mtime_ns
        except FileNotFoundError:
            return
        try:
            saved = target.stat().st_mtime_ns
        except FileNotFoundError:
            saved = None
        if saved is None or written >= saved:
            _ = read_count_value(source)
            _ = source.replace(target)
        else:
            source.unlink(missing_ok=True)

    if source != target:
        migrate_once(source, target.parent / ".counts.lock", move)


def migrate_once(source: Path, lock: Path, move: Callable[[], None]) -> None:
    """Move the file or leave it with a failure marker."""
    failed = source.with_name(f".{source.name}.migration-failed")
    version = "unreadable"
    try:
        _ = source.stat()
        with file_lock.exclusive(lock, wait=False) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                return
            status = source.stat()
            version = f"{status.st_dev}:{status.st_ino}:{status.st_mtime_ns}:{status.st_size}"
            failed_version = _failed_version(failed)
            if failed_version != version:
                try:
                    move()
                except READ_ERRORS as error:
                    _record_failure(source, failed, version, error, log=failed_version is not None)
    except FileNotFoundError:
        return
    except OSError as error:
        failed_version = _failed_version(failed)
        if failed_version != version:
            _record_failure(source, failed, version, error, log=failed_version is not None)


def _failed_version(failed: Path) -> str | None:
    try:
        return failed.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except READ_ERRORS as error:
        print(f"legacy review migration: {failed}: {error}", file=sys.stderr)
        return None


def _record_failure(source: Path, failed: Path, version: str, error: Exception, *, log: bool) -> None:
    try:
        write_text_atomic(failed, version)
    except OSError:
        pass
    if log:
        print(f"legacy review migration: {source}: {error}", file=sys.stderr)
