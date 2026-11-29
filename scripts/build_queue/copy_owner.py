"""Name the owner of a copy: the gate that holds it, its copy record, or the staff member at its worktree."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import re
import sys

from scripts.buildlog.store import host_name
from scripts.lib import copy_record
from scripts.production import staff


OWNER = re.compile(r"[a-z0-9][a-z0-9_-]*")


@dataclass(frozen=True)
class ActiveGate:
    """The caller holds the copy for the gate."""

    tree: Path
    source: Path
    owner: str


ACTIVE_GATES: ContextVar[tuple[ActiveGate, ...]] = ContextVar("active_gate_checkouts", default=())


COPY_ERROR_STATUS = 2


class CopyError(Exception):
    """An invalid request or an unavailable checkout."""

    exit_code: int = COPY_ERROR_STATUS


def checked_owner(owner: str) -> str:
    if not OWNER.fullmatch(owner):
        raise CopyError(f"{owner!r}: owner must match [a-z0-9][a-z0-9_-]*")
    return owner


def recorded_owner(source: Path, *,
                   intent: copy_record.RemovalIntentAccess = copy_record.RemovalIntentAccess.RECOVER) -> str:
    """Use the standing checkout owner, copy owner or staff owner; empty when none is recorded."""
    for active in reversed(ACTIVE_GATES.get()):
        if active.tree == source.resolve():
            return active.owner
    from scripts.lib import scratch

    record = scratch.task_of(source, intent=intent)
    if isinstance(record, copy_record.Registered):
        owner = record.fields.get("owner_unit")
        if isinstance(owner, str):
            return checked_owner(owner)
    try:
        snapshot = staff.local_snapshot()
        machine = host_name() or ("mac" if sys.platform == "darwin" else "natedev")
        member = snapshot.by_worktree(machine, source.resolve())
        if member is not None:
            return str(member.id)
    except staff.StaffUnreadable:
        pass
    return ""
