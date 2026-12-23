"""Read the staff folders that a sweep must protect."""

from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from scripts.agents import remote
from scripts.production import staff


def local_published_folders() -> Iterator[Path]:
    """Read published folders from the local staff replica."""
    return staff.local_snapshot().published_folders(remote.local_machine())


class PublishedFolders(NamedTuple):
    homes: Iterator[Path]
    retirements: Iterator[Path]


def _published_folders(record: staff.StaffSnapshot) -> PublishedFolders:
    machine = remote.local_machine()
    return PublishedFolders(record.staff_homes(machine), record.open_retirement_folders(machine))


def local_folder_sources() -> PublishedFolders:
    return _published_folders(staff.local_snapshot())


def authority_published_folders() -> PublishedFolders:
    """Require a complete record from the staff authority before removal."""
    record = staff.authority_snapshot()
    if record.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise OSError("the staff authority snapshot is incomplete")
    return _published_folders(record)
