"""Read the local staff enrollment fields and bound the guard reads."""
from __future__ import annotations

import json
import math
import os
import re
import signal
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import current_thread, main_thread
from typing import cast

from scripts.production.production_names import MERGE_CHECKOUT_FIELD

ENROLLMENT_TIMEOUT = "The local enrollment check exceeded its deadline."


GUARD_ENROLLMENT_FIELDS = frozenset(("schema", "rows"))
GUARD_UNRELATED_FIELDS = frozenset(("pending_retire", "inputs", "retirement_cleanup", "priority_request_proofs",
                                   "design_workers", "sealed_design_starts"))
_STAFF_KINDS = frozenset(("showrunner", "unit", "worker", "producer", "session"))
_STAFF_ID = re.compile(r"(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|s[a-z0-9]{11})")
_staff_reads: ContextVar[dict[Path, str] | None] = ContextVar("retained_staff_reads", default=None)


class GuardMembership(Enum):
    UNENROLLED = "unenrolled"
    NEEDS_AUTHORITY = "needs authority"


@dataclass(frozen=True)
class MatchingShowrunner:
    fields: dict[str, object]


def default_staff_record_path() -> Path:
    return Path.home() / ".local/state/staff/staff.json"


@contextmanager
def retain_local_staff_read() -> Generator[None]:
    """Reuse the staff file contents during one guard read phase."""
    token = _staff_reads.set({})
    try:
        yield
    finally:
        _staff_reads.reset(token)


def read_staff_text(path: Path) -> str:
    retained = _staff_reads.get()
    if retained is not None and path in retained:
        return retained[path]
    text = path.read_text(encoding="utf-8")
    if retained is not None:
        retained[path] = text
    return text


def staff_fields(text: str) -> dict[str, object]:
    fields = cast(object, json.loads(text))
    if not isinstance(fields, dict):
        raise ValueError("staff record must be an object")
    record = cast(dict[str, object], fields)
    schema = record.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        raise ValueError(f"unsupported staff schema: {schema!r}")
    return record


def guard_member(fields: dict[str, object], session: str) -> MatchingShowrunner | GuardMembership:
    if fields.keys() - GUARD_ENROLLMENT_FIELDS - GUARD_UNRELATED_FIELDS:
        return GuardMembership.NEEDS_AUTHORITY
    rows = fields.get("rows")
    if not isinstance(rows, list):
        return GuardMembership.NEEDS_AUTHORITY

    def classify(value: object) -> MatchingShowrunner | GuardMembership:
        if not isinstance(value, dict):
            return GuardMembership.NEEDS_AUTHORITY
        row = cast(dict[str, object], value)
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in _STAFF_KINDS:
            return GuardMembership.NEEDS_AUTHORITY
        if kind == "showrunner":
            current = row.get("current_session", row.get("id"))
            if not isinstance(current, str) or not _STAFF_ID.fullmatch(current):
                return GuardMembership.NEEDS_AUTHORITY
            if current == session:
                return MatchingShowrunner(row)
        return GuardMembership.UNENROLLED

    relevant = filter(lambda member: member is not GuardMembership.UNENROLLED,
                      map(classify, cast(list[object], rows)))
    first = next(relevant, GuardMembership.UNENROLLED)
    if isinstance(first, MatchingShowrunner) and next(relevant, GuardMembership.UNENROLLED) is not GuardMembership.UNENROLLED:
        return GuardMembership.NEEDS_AUTHORITY
    return first


def local_guard_candidate(session: str) -> MatchingShowrunner | GuardMembership:
    from scripts.agents import remote
    from scripts.lib import conf, machines

    override = os.environ.get("STAFF_FILE")
    if not override:
        # The configured Linux workstation owns the staff record.
        with conf.diagnostics(report=False):
            owner, = filter(lambda workstation: workstation.platform == "linux", machines.workstations())
        names = frozenset(map(str.casefold, (owner.alias, *owner.host_names)))
        if remote.local_machine().casefold() not in names:
            return GuardMembership.UNENROLLED
    path = Path(override).expanduser() if override else default_staff_record_path()
    return guard_member(staff_fields(read_staff_text(path)), session)


def declares_merge_checkout(lines: Sequence[str]) -> bool:
    marker = f"- **{MERGE_CHECKOUT_FIELD}:**"
    return any(map(lambda line: line.startswith(marker), lines))


def legacy_showrunner(member: MatchingShowrunner) -> bool:
    """Check whether the saved live document lacks a merge checkout."""
    fields = member.fields
    identity = fields.get("id")
    if (not isinstance(identity, str) or not _STAFF_ID.fullmatch(identity)
            or not isinstance(fields.get("name"), str) or "parent" not in fields
            or "design_claim" in fields or "worktree" in fields):
        return False
    match fields.get("doc"):
        case {"machine": str() as machine, "path": str() as path, "state": "live"}:
            document = Path(path)
            if machine and machine == machine.strip() and document.is_absolute():
                return not declares_merge_checkout(document.read_text(encoding="utf-8").splitlines())
        case _:
            pass
    return False


def hook_io_overhead() -> float:
    from scripts.lib import conf

    with conf.diagnostics(report=False):
        config = conf.read_or_repository("showrunner_write_guard", missing_keys_from_repository=True)
        seconds = config.value("hook_io_overhead_seconds", float, recover_invalid=False)
    if not math.isfinite(seconds) or seconds < 0.001:
        raise ValueError("invalid showrunner guard hook I/O allowance")
    return seconds


class EnrollmentDeadline(BaseException):
    """Send an expired read deadline past the handlers for staff and document errors."""


def can_set_alarm() -> bool:
    return current_thread() is main_thread() and not any(signal.getitimer(signal.ITIMER_REAL))


@contextmanager
def enrollment_read_limit(deadline: float) -> Generator[None]:
    """Bound enrollment reads without changing an active caller timer."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)
    if not can_set_alarm():
        yield
        return

    active = True

    def expire(signum: int, frame: object) -> None:
        del signum, frame
        if active:
            raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)

    handler = signal.signal(signal.SIGALRM, expire)
    try:
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, remaining)
            yield
        finally:
            active = False
    finally:
        # Discard an alarm that arrives before the previous handler is restored.
        _ = signal.signal(signal.SIGALRM, signal.SIG_IGN)
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            _ = signal.signal(signal.SIGALRM, handler)
