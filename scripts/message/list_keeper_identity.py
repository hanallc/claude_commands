"""Find the session that holds the List producer row, by its fixed staff id."""
from dataclasses import dataclass

from scripts.production import staff


@dataclass(frozen=True)
class KeeperHolder:
    """The native conversation on the live List producer row."""

    native: staff.StaffId


@dataclass(frozen=True)
class NoKeeperHolder:
    """No live record holds the List producer row."""


def holder() -> KeeperHolder | NoKeeperHolder:
    """Read the live record at each use; the retained local copy is never read."""
    try:
        row = staff.snapshot().by_id(staff.list_keeper_id())
    except (staff.StaffUnreadable, staff.ListKeeperUnset):
        return NoKeeperHolder()
    return KeeperHolder(row.current_session) if row is not None and row.kind == "producer" else NoKeeperHolder()
