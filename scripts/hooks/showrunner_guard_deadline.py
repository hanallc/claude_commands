"""Read the local staff enrollment fields and bound the guard reads."""
from __future__ import annotations

import json
import math
import os
import re
import signal
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import current_thread, main_thread
from typing import Literal, cast

from scripts.agents.staff_record import (
    GuardMembership as GuardMembership,
    MatchingShowrunner as MatchingShowrunner,
    declares_merge_checkout,
    default_staff_record_path,
    guard_member,
    read_staff_text,
    retain_local_staff_read as retain_local_staff_read,
    retained_staff_text,
    reuse_staff_text,
)

GUARD_REPORT_PREFIX = "showrunner guard report: "
ENROLLMENT_TIMEOUT = "The local enrollment check exceeded its deadline."
CODEX_TOOLS = frozenset(("Bash", "apply_patch"))
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class Unknown:
    scope: Literal["identity", "target"]
    reason: str

    def diagnostic(self) -> str:
        reason = " ".join(self.reason.splitlines())
        return f"showrunner guard: unknown {self.scope}: {reason}"


@dataclass(frozen=True)
class CodexEnrollmentProbe:
    deadline: float
    member: MatchingShowrunner | GuardMembership | Unknown
    staff_text: dict[Path, str]

    def retain_staff_text(self) -> None:
        """Keep the probe read available to the authority reader."""
        reuse_staff_text(self.staff_text)


def probe_codex_enrollment(raw: str, *, check_legacy: bool) -> CodexEnrollmentProbe | None:
    """Check enrollment before importing the policy."""
    try:
        payload = cast(object, json.loads(raw))
        match payload:
            case {"tool_name": str() as tool, "session_id": str() as session} if tool in CODEX_TOOLS and SESSION_ID.fullmatch(session):
                pass
            case _:
                return None
        deadline = time.monotonic() + hook_io_overhead()
    except (OSError, ValueError, RecursionError):
        return None
    member: MatchingShowrunner | GuardMembership | Unknown = GuardMembership.NEEDS_AUTHORITY
    with retain_local_staff_read():
        try:
            with enrollment_read_limit(deadline):
                member = local_guard_candidate(session)
                if check_legacy and isinstance(member, MatchingShowrunner) and has_no_merge_checkout(member):
                    member = GuardMembership.UNENROLLED
        except (EnrollmentDeadline, Exception):
            pass
        return CodexEnrollmentProbe(deadline, member, retained_staff_text())


def staff_fields(text: str) -> dict[str, object]:
    fields = cast(object, json.loads(text))
    if not isinstance(fields, dict):
        raise ValueError("staff record must be an object")
    record = cast(dict[str, object], fields)
    schema = record.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        raise ValueError(f"unsupported staff schema: {schema!r}")
    return record


def local_guard_candidate(session: str) -> MatchingShowrunner | GuardMembership | Unknown:
    from scripts.agents import remote

    override = os.environ.get("STAFF_FILE")
    try:
        if not remote.is_staff_host():
            return GuardMembership.UNENROLLED
    except (OSError, ValueError) as error:
        return Unknown("identity", str(error))
    path = Path(override).expanduser() if override else default_staff_record_path()
    return guard_member(staff_fields(read_staff_text(path)), session)


def has_no_merge_checkout(member: MatchingShowrunner) -> bool:
    """Check whether the row lacks a live document that declares a merge checkout."""
    fields = member.fields
    match fields.get("doc"):
        case {"path": str() as path, "state": "live"}:
            return not declares_merge_checkout(Path(path).read_text(encoding="utf-8").splitlines())
        case _:
            return True


class GuardEnrollmentCheck(Enum):
    UNENROLLED = "unenrolled"
    NEEDS_GUARD = "needs guard"
    TIMED_OUT = "timed out"


def check_local_enrollment(session: object) -> GuardEnrollmentCheck | Unknown:
    """Skip only when the local record proves the session has no enrollment."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return GuardEnrollmentCheck.NEEDS_GUARD
    if not can_set_alarm():
        return GuardEnrollmentCheck.NEEDS_GUARD
    try:
        deadline = time.monotonic() + hook_io_overhead()
        with enrollment_read_limit(deadline):
            member = local_guard_candidate(session)
            if isinstance(member, Unknown):
                return member
            if (member is GuardMembership.UNENROLLED
                    or isinstance(member, MatchingShowrunner)
                    and has_no_merge_checkout(member)):
                return GuardEnrollmentCheck.UNENROLLED
    except EnrollmentDeadline:
        return GuardEnrollmentCheck.TIMED_OUT
    except Exception:
        return GuardEnrollmentCheck.NEEDS_GUARD
    return GuardEnrollmentCheck.NEEDS_GUARD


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
