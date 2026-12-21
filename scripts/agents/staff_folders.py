"""Read the staff folders that a sweep must protect."""

from collections.abc import Iterator
from pathlib import Path

from scripts.agents import remote
from scripts.production import staff


def local_published_folders() -> Iterator[Path]:
    """Read published folders from the local staff replica."""
    return staff.local_snapshot().published_folders(remote.local_machine())


def authority_published_folders() -> Iterator[Path]:
    """Require a complete record from the staff authority before removal."""
    record = staff.authority_snapshot()
    if record.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise OSError("the staff authority snapshot is incomplete")
    return record.published_folders(remote.local_machine())
