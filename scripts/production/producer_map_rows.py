"""Check a producer_map row against the staff record."""
from __future__ import annotations

from scripts.lib import conf
from scripts.lib.waiting_rows import NAMED_ROWS
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind, staff_kind

MAPPED_KINDS: tuple[staff.Kind, ...] = ("showrunner", "unit")


def check_row(key: str, value: str) -> None:
    """Refuse a row unless its key is an active showrunner or unit id and its value an active producer id."""
    members = staff.snapshot()
    member = members.by_id(staff.StaffId(key))
    if member is None or base_kind(member.kind) not in MAPPED_KINDS or member not in staff.active(members, member.kind):
        raise conf.Unusable(f"{NAMED_ROWS}: {key}: not the staff id of an active showrunner or unit")
    producer_kind = staff_kind("producer", test=is_test_kind(member.kind))
    if value not in {row.id for row in staff.active(members, producer_kind)}:
        raise conf.Unusable(f"{NAMED_ROWS}: {key}={value}: not the staff id of an active producer")
