"""Read and validate the local staff record fields."""
from __future__ import annotations

import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import Literal, Required, TypedDict, cast

from scripts.production.development_roles import TEST_KINDS, BaseKind, TestKind, base_kind
from scripts.production.production_names import MERGE_CHECKOUT_FIELD

OWNER_MACHINE = "natedev"

GUARD_ENROLLMENT_FIELDS = frozenset(("schema", "rows", "completeness"))
GUARD_UNRELATED_FIELDS = frozenset(("pending_retire", "inputs", "retirement_cleanup", "retired_test_model_keys",
                                   "retired_test_unit_worktrees",
                                   "priority_request_proofs", "design_workers", "sealed_design_starts",
                                   "publication_receipts"))
Kind = Literal[BaseKind, TestKind]
STAFF_KINDS: tuple[Kind, ...] = ("showrunner", "unit", "worker", "producer", "session", *TEST_KINDS)
UnitType = Literal["direct", "merge", "style"]
UNIT_TYPES: tuple[UnitType, ...] = ("direct", "merge", "style")
_STAFF_ID = re.compile(r"(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|s[a-z0-9]{11})")
_staff_reads: ContextVar[dict[Path, str] | None] = ContextVar("retained_staff_reads", default=None)


class StaffCompleteness(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class GuardMembership(Enum):
    UNENROLLED = "unenrolled"
    NEEDS_AUTHORITY = "needs authority"


class OtherMatchingMember(Enum):
    MATCH = "matching session in another staff role"


@dataclass(frozen=True)
class MatchingShowrunner:
    fields: dict[str, object]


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


def validate_staff_locations(row: dict[str, object], kind: Kind) -> None:
    role = base_kind(kind)
    if "worktree" in row:
        _validate_row_location(row["worktree"], "worktree", role, "unit", ("present", "removed"))
    if "doc" in row:
        _validate_row_location(row["doc"], "doc", role, "showrunner", ("live", "wrapped"))


def _validate_optional_row_fields(row: dict[str, object], kind: Kind) -> None:
    validate_staff_locations(row, kind)
    kind = base_kind(kind)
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
    identity, raw_kind, name, parent = row["id"], row["kind"], row["name"], row["parent"]
    if not valid_staff_id(identity):
        raise ValueError("invalid staff id")
    if raw_kind not in STAFF_KINDS:
        raise ValueError("invalid staff kind")
    if base_kind(raw_kind) == "unit" and row.get("unit_type", "direct") not in UNIT_TYPES:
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
    _validate_optional_row_fields(row, raw_kind)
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


def retained_staff_text() -> dict[Path, str]:
    """Return the contents saved during this read phase."""
    return _staff_reads.get() or {}


def reuse_staff_text(text: dict[Path, str]) -> None:
    """Add the probe contents to the current read phase."""
    if (retained := _staff_reads.get()) is not None:
        retained.update(text)


def read_staff_text(path: Path) -> str:
    retained = _staff_reads.get()
    if retained is not None and path in retained:
        return retained[path]
    text = path.read_text(encoding="utf-8")
    if retained is not None:
        retained[path] = text
    return text


def guard_member(fields: dict[str, object], session: str) -> MatchingShowrunner | GuardMembership:
    if fields.keys() - GUARD_ENROLLMENT_FIELDS - GUARD_UNRELATED_FIELDS:
        return GuardMembership.NEEDS_AUTHORITY
    if fields.get("completeness", StaffCompleteness.COMPLETE) != StaffCompleteness.COMPLETE:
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


def declares_merge_checkout(lines: Sequence[str]) -> bool:
    marker = f"- **{MERGE_CHECKOUT_FIELD}:**"
    return any(map(lambda line: line.startswith(marker), lines))
