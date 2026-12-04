"""Run a migration once for a legacy review file."""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic


READ_ERRORS = (OSError, ValueError, OverflowError, TypeError, KeyError, AttributeError, RecursionError)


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
            if _failed_version(failed) != version:
                try:
                    move()
                except READ_ERRORS as error:
                    _log_failure(source, failed, version, error)
    except FileNotFoundError:
        return
    except OSError as error:
        _log_failure(source, failed, version, error)


def _failed_version(failed: Path) -> str:
    try:
        return failed.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _log_failure(source: Path, failed: Path, version: str, error: Exception) -> None:
    try:
        if _failed_version(failed) == version:
            return
        write_text_atomic(failed, version)
    except OSError:
        pass
    print(f"legacy review migration: {source}: {error}", file=sys.stderr)
