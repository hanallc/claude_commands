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
from typing import Literal, Required, TypedDict, cast

from scripts.production.production_names import MERGE_CHECKOUT_FIELD

GUARD_REPORT_PREFIX = "showrunner guard report: "
ENROLLMENT_TIMEOUT = "The local enrollment check exceeded its deadline."
CODEX_TOOLS = frozenset(("Bash", "apply_patch"))
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


GUARD_ENROLLMENT_FIELDS = frozenset(("schema", "rows"))
GUARD_UNRELATED_FIELDS = frozenset(("pending_retire", "inputs", "retirement_cleanup", "priority_request_proofs",
                                   "design_workers", "sealed_design_starts"))
Kind = Literal["showrunner", "unit", "worker", "producer", "session"]
STAFF_KINDS: tuple[Kind, ...] = ("showrunner", "unit", "worker", "producer", "session")
UnitType = Literal["direct", "merge", "style"]
UNIT_TYPES: tuple[UnitType, ...] = ("direct", "merge", "style")
_STAFF_ID = re.compile(r"(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|s[a-z0-9]{11})")
_staff_reads: ContextVar[dict[Path, str] | None] = ContextVar("retained_staff_reads", default=None)


class GuardMembership(Enum):
    UNENROLLED = "unenrolled"
    NEEDS_AUTHORITY = "needs authority"


class OtherMatchingMember(Enum):
    MATCH = "matching session in another staff role"


@dataclass(frozen=True)
class MatchingShowrunner:
    fields: dict[str, object]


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
        retained = _staff_reads.get()
        if retained is not None:
            retained.update(self.staff_text)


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
        return CodexEnrollmentProbe(deadline, member, _staff_reads.get() or {})


class StaffRowFields(TypedDict, total=False):
    id: Required[str]
    kind: Required[Kind]
    name: Required[str]
    parent: Required[str | None]
    current_session: str
    unit_type: UnitType
    run: str
    former_names: list[str]


def valid_staff_id(value: object) -> bool:
    return isinstance(value, str) and _STAFF_ID.fullmatch(value) is not None


def _location(value: object) -> bool:
    match value:
        case {"machine": str() as machine, "path": str() as path}:
            return bool(machine) and machine == machine.strip() and path.startswith("/")
        case _:
            return False


def _valid_design_claim(value: object) -> bool:
    if not isinstance(value, str):
        return False
    design, _, role = value.partition("/")
    return role in ("designer", "reviewer") and len(design) == 36 and valid_staff_id(design)


def _validate_hold(value: object, label: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must contain since, by and why")
    hold = cast(dict[str, object], value)
    if not all(map(lambda key: isinstance(hold.get(key), str), ("since", "by", "why"))):
        raise ValueError(f"{label} must contain since, by and why as strings")
    if label == "paused" and not isinstance(hold.get("keep_workers", False), bool):
        raise ValueError("paused keep_workers must be a boolean")


def validate_staff_locations(row: dict[str, object], kind: str) -> None:
    if "worktree" in row:
        _validate_row_location(row["worktree"], "worktree", kind, "unit", ("present", "removed"))
    if "doc" in row:
        _validate_row_location(row["doc"], "doc", kind, "showrunner", ("live", "wrapped"))


def _validate_optional_row_fields(row: dict[str, object], kind: str) -> None:
    validate_staff_locations(row, kind)
    if kind == "session":
        match row.get("launch_folder"):
            case {"machine": str(), "path": str()} as folder:
                if not _location(folder):
                    raise ValueError("a staff location requires a machine name and an absolute path")
            case _:
                raise ValueError("launch_folder requires a machine and path")
    if "paused" in row:
        _validate_hold(row["paused"], "paused")
    if "exited" in row:
        _validate_hold(row["exited"], "exited")
    if "resume_pending" in row:
        value = row["resume_pending"]
        if not isinstance(value, dict):
            raise ValueError("pending resume must be an object")
        pending = cast(dict[str, object], value)
        key = pending.get("key")
        if not isinstance(key, str) or not key:
            raise ValueError("pending resume requires a key")
        _validate_hold(pending.get("original_pause"), "paused")
    if "design_claim" in row and (kind != "worker" or not _valid_design_claim(row["design_claim"])):
        raise ValueError("invalid design worker claim")
    if "top_item" in row:
        number = row["top_item"]
        revision = row.get("top_item_revision", "legacy")
        if kind != "producer" or type(number) is not int or number < 1:
            raise ValueError("invalid producer top item")
        if not isinstance(revision, str) or not (revision == "legacy" or re.fullmatch(r"[a-f0-9]{32}", revision)):
            raise ValueError("invalid top priority revision")
    if "clone_of" in row and (kind != "producer" or not valid_staff_id(row["clone_of"]) or row["clone_of"] == row["id"]):
        raise ValueError("invalid producer clone source")
    if "code_mode" in row and (kind not in ("unit", "showrunner") or row["code_mode"] is not True):
        raise ValueError("invalid code_mode")
    if "showrunner_log" in row:
        log = row["showrunner_log"]
        if kind != "showrunner" or not isinstance(log, str):
            raise ValueError("invalid showrunner_log")
        if log.startswith("/") or not Path(log).parts or ".." in log.split("/"):
            raise ValueError("showrunner_log must name a file relative to the showrunner folder")


def _validate_row_location(value: object, key: str, kind: str, owner: str, states: tuple[str, str]) -> None:
    if kind not in ("producer", owner):
        raise ValueError(f"{kind} cannot hold {key}")
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    location = cast(dict[str, object], value)
    if not {"machine", "path", "state"} <= location.keys():
        raise ValueError(f"{key} requires machine, path and state")
    if not isinstance(location["machine"], str) or not isinstance(location["path"], str):
        raise ValueError(f"invalid {key} location")
    state = location["state"]
    if state not in states:
        raise ValueError(f"invalid {key} state: {state!r}")
    if key == "worktree" and state == "removed" and "branch" in location:
        branch = location["branch"]
        if not isinstance(branch, str):
            raise ValueError("worktree.branch must be a string")
        if not branch or re.search(r"\s", branch):
            raise ValueError(f"invalid parked branch: {branch!r}")
    if not _location(location):
        raise ValueError("a staff location requires a machine name and an absolute path")


def staff_row_fields(value: object) -> StaffRowFields:
    """Validate the required fields before projecting or decoding a staff row."""
    if not isinstance(value, dict):
        raise ValueError("staff row must be an object")
    row = cast(dict[str, object], value)
    if not {"id", "kind", "name", "parent"} <= row.keys():
        raise ValueError("staff row must contain id, kind, name and parent")
    identity, kind, name, parent = row["id"], row["kind"], row["name"], row["parent"]
    if not valid_staff_id(identity):
        raise ValueError("invalid staff id")
    if kind not in STAFF_KINDS:
        raise ValueError("invalid staff kind")
    if kind == "unit" and row.get("unit_type", "direct") not in UNIT_TYPES:
        raise ValueError("invalid unit_type")
    if not isinstance(name, str):
        raise ValueError("staff name must be a string")
    if parent is not None and not valid_staff_id(parent):
        raise ValueError("invalid staff parent id")
    if not valid_staff_id(row.get("current_session", identity)):
        raise ValueError("invalid current session")
    if "run" in row and (not isinstance(row["run"], str) or not row["run"]):
        raise ValueError("staff run must be a nonempty path string")
    if "former_names" in row:
        names = row["former_names"]
        if not isinstance(names, list) or not all(map(lambda name: isinstance(name, str), cast(list[object], names))):
            raise ValueError("invalid former_names")
    _validate_optional_row_fields(row, cast(str, kind))
    return cast(StaffRowFields, cast(object, row))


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

    def classify(value: object) -> MatchingShowrunner | GuardMembership | OtherMatchingMember:
        try:
            fields = staff_row_fields(value)
        except ValueError:
            return GuardMembership.NEEDS_AUTHORITY
        row = cast(dict[str, object], value)
        if fields.get("current_session", fields["id"]) != session:
            return GuardMembership.UNENROLLED
        return MatchingShowrunner(row) if fields["kind"] == "showrunner" else OtherMatchingMember.MATCH

    relevant = filter(lambda member: member is not GuardMembership.UNENROLLED,
                      map(classify, cast(list[object], rows)))
    first = next(relevant, GuardMembership.UNENROLLED)
    if first is GuardMembership.NEEDS_AUTHORITY or next(relevant, None) is not None:
        return GuardMembership.NEEDS_AUTHORITY
    return GuardMembership.UNENROLLED if first is OtherMatchingMember.MATCH else first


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


def declares_merge_checkout(lines: Sequence[str]) -> bool:
    marker = f"- **{MERGE_CHECKOUT_FIELD}:**"
    return any(map(lambda line: line.startswith(marker), lines))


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
