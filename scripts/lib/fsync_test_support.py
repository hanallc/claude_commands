"""Skip disk durability for fixture files; tests remove their temporary folders, so a sync to disk only costs time."""
from __future__ import annotations

from contextlib import AbstractContextManager
import os
from unittest import mock


def skip_fsync(descriptor: int) -> None:
    """Keep the descriptor check of os.fsync and skip the write to disk."""
    _ = os.fstat(descriptor)


def fsync_skipped() -> AbstractContextManager[object]:
    """Skip disk syncs inside the context; a test that patches os.fsync itself still sees its own patch."""
    return mock.patch.object(os, "fsync", new=skip_fsync)
