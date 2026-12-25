"""Skip disk durability for fixture files; tests remove their temporary folders, so a sync to disk only costs time."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, suppress
import os
import sqlite3
from typing import cast
from unittest import mock


def skip_fsync(descriptor: int) -> None:
    """Keep the descriptor check of os.fsync and skip the write to disk."""
    _ = os.fstat(descriptor)


def fsync_skipped() -> AbstractContextManager[object]:
    """Skip disk syncs inside the context; a test that patches os.fsync itself still sees its own patch."""
    return mock.patch.object(os, "fsync", new=skip_fsync)


@contextmanager
def disk_syncs_skipped() -> Generator[None]:
    """Skip the disk syncs of Python files and of SQLite connections inside the context.

    A fixture repository needs the Git setting core.fsync=none in addition.
    """
    connect = cast(Callable[..., sqlite3.Connection], sqlite3.connect)

    def connect_without_syncs(*arguments: object, **options: object) -> sqlite3.Connection:
        connection = connect(*arguments, **options)
        # A test can open a locked file or a file that is no database. Its own first statement then shows the error.
        with suppress(sqlite3.Error):
            _ = connection.execute("PRAGMA synchronous=OFF")
        return connection

    with fsync_skipped(), mock.patch.object(sqlite3, "connect", new=connect_without_syncs):
        yield
