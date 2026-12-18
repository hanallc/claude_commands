"""Give tests a lane exempt unit: its staff ID in the config and its row in a staff record."""
from __future__ import annotations

from contextlib import AbstractContextManager
from unittest import mock

from scripts.production import staff

EXEMPT_ID = staff.StaffId("00000000-0000-4000-8000-0000000000e1")
EXEMPT_NAME = "merge-unit"
EXEMPT_LINE = f"lanes.exempt_unit={EXEMPT_ID}\n"
EXEMPT_ROW = staff.StaffRow(EXEMPT_ID, "unit", EXEMPT_NAME, staff.ReportsTo(staff.StaffId("00000000-0000-4000-8000-0000000000e0")),
                            current_session=staff.StaffId("00000000-0000-4000-8000-0000000000e2"))


def exempt_staff() -> AbstractContextManager[object]:
    """Read a staff record that holds only the exempt unit row."""
    return mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((EXEMPT_ROW,)))
