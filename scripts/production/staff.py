#!/usr/bin/env python3
"""The production staff record, stored once on natedev for both workstations."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

if __name__ == "__main__":
    # The CLI and its runtime readers use the same staff types.
    from scripts.production import staff as staff_cli

    raise SystemExit(staff_cli.main())

import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Mapping, Callable, Generator, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum, StrEnum
from functools import cached_property
from importlib import import_module
from itertools import chain
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, ClassVar, IO, Literal, NamedTuple, NewType, Protocol, Required, Self, TypedDict, TypeVar, cast, override
from uuid import UUID, uuid4

from scripts.agents import staff_record
from scripts.agents.staff_record import (
    GUARD_ENROLLMENT_FIELDS as GUARD_ENROLLMENT_FIELDS,
    GUARD_UNRELATED_FIELDS as GUARD_UNRELATED_FIELDS,
    GuardMembership as GuardMembership,
    Kind as Kind,
    NativeFamily as NativeFamily,
    OWNER_MACHINE as OWNER_MACHINE,
    STAFF_KINDS as _KINDS,
    StaffCompleteness as StaffCompleteness,
    StaffId as StaffId,
    UNIT_TYPES as UNIT_TYPES,
    UnitType as UnitType,
    declares_merge_checkout as declares_merge_checkout,
    retain_local_staff_read as retain_local_staff_read,
)
from scripts.lib import conf
from scripts.production.development_roles import (
    TEST_KINDS, BaseKind, base_kind, document_job_caller_kind, is_test_kind, is_test_role, staff_kind,
)
from scripts.production.document_callers import SessionAddress, SessionCaller

# The status line imports this module on each refresh. Defer imports for other paths.
if TYPE_CHECKING:
    from scripts.lib import lock_holder
    import argparse
    import subprocess

PAUSE_MESSAGE_KINDS: tuple[BaseKind, ...] = ("unit", "showrunner", "producer")


class MailboxOwner(StrEnum):
    """The program that saves and delivers the mail for `staff:<id>` of one row."""

    SEND_PY = "send.py"
    CARGO_COURIER = "cargo-courier"


@dataclass(frozen=True)
class UnknownMailboxOwner:
    """The row names an owner that this copy does not know. No sender can use the row."""

    value: object


class Duty(StrEnum):
    SCRATCH_FOLDER_CLEANER = "scratch-folder-cleaner"
    SIMPLIFY_REPORTS = "simplify-reports"
    AWS_COST_CHANGES = "aws-cost-changes"
    AWS_NOTICES = "aws-notices"
    BACKUP_ALERTS = "backup-alerts"
    PROMPT_LEDGER_ALERTS = "prompt-ledger-alerts"
    UNROUTED_ALERTS = "unrouted-alerts"
    MESSAGE_OWNER_NOTICES = "message-owner-notices"
    UNIT_ANOMALIES = "unit-anomalies"
    SHOWRUNNER_FAULTS = "showrunner-faults"
    SETTINGS_KEY_NOTICES = "settings-key-notices"
    AWS_SPENDING_GUARD_ALERTS = "aws-spending-guard-alerts"
    VAULT_SAVE_ALERTS = "vault-save-alerts"
    ACCOUNT_LAUNCH_WARNINGS = "account-launch-warnings"
    BUILD_FOLDER_SWEEP_ALERTS = "build-folder-sweep-alerts"
    GATE_ALERTS = "gate-alerts"
    TEMPLATE_FIX_NOTICES = "template-fix-notices"
    QUOTA_NOTICES = "quota-notices"
    AWS_GATE_FAULTS = "aws-gate-faults"
    BUILD_QUEUE_ALERTS = "build-queue-alerts"
    MACHINE_OUTAGE_ALERTS = "machine-outage-alerts"
    DISK_FLOOR_ALERTS = "disk-floor-alerts"
    NO_WORKER_MODE_NOTICES = "no-worker-mode-notices"
    GO_COPIES = "go-copies"
    CHANGE_RECORD_ALERTS = "change-record-alerts"
    BUILD_READING_ALERTS = "build-reading-alerts"
    ACCOUNT_FAULTS = "account-faults"
    MOVE_FAULTS = "move-faults"
    SAVE_FAULTS = "save-faults"
    # The receiver of the line that `worktrees.py finish` prints for a pushed branch that is not on main.
    KEPT_BRANCHES = "kept-branches"
    # The showrunner whose name fills the agent values of push text examples (List 3021).
    SAMPLE_ALERT_MESSAGE_AGENT = "sample-alert-message-agent"
    # The producer that answers a New item question when the asked agent and its producer are gone (List 5816).
    MISSING_AGENT_QUESTIONS = "missing-agent-questions"
    # The unit that delivers urgent messages to each family (List 6211).
    CLAUDE_DELIVERY = "claude-delivery"
    CODEX_DELIVERY = "codex-delivery"


# Only one kind of staff can hold each of these duties.
DUTY_KINDS: Mapping[Duty, Kind] = {Duty.SAMPLE_ALERT_MESSAGE_AGENT: "showrunner", Duty.MISSING_AGENT_QUESTIONS: "producer"}
# The holder of a delivery duty runs on the family that it delivers to.
DELIVERY_FAMILY: Mapping[Duty, NativeFamily] = {Duty.CLAUDE_DELIVERY: "claude", Duty.CODEX_DELIVERY: "codex"}


@dataclass(frozen=True)
class NoDutyHolder:
    """No current staff row holds the duty."""


@dataclass(frozen=True)
class UnitDetails:
    value: UnitType


@dataclass(frozen=True)
class NotUnit:
    """The staff member is not a unit."""


WorkerRole = Literal["impl", "test", "review", "fix", "astra-designer", "astra-reviewer"]
DocumentJobRole = Literal["designer", "reviewer"]
ORDINARY_WORKER_ROLES: tuple[WorkerRole, ...] = ("impl", "test", "review", "fix")
WORKER_ROLES: tuple[WorkerRole, ...] = (*ORDINARY_WORKER_ROLES, "astra-designer", "astra-reviewer")


def shown_worker_role(role: str) -> str:
    return role.removeprefix("astra-")


@dataclass(frozen=True)
class KnownWorkerRole:
    value: WorkerRole

    @property
    def shown(self) -> str:
        """The name that a person sees. Saved records keep the value."""
        return shown_worker_role(self.value)


@dataclass(frozen=True)
class WorkerRoleUnknown:
    """No dispatch has recorded the worker role."""


@dataclass(frozen=True)
class SessionHome:
    path: Path


@dataclass(frozen=True)
class HomeUnknown:
    """No pane start has recorded the session home."""


@dataclass(frozen=True)
class ReportsTo:
    id: StaffId


@dataclass(frozen=True)
class StaffRoot:
    """The staff member has no parent."""


@dataclass(frozen=True)
class ClaudeBackend:
    """The worker runs in Claude."""
    family: ClassVar[str] = "claude"


@dataclass(frozen=True)
class CodexBackend:
    family: ClassVar[str] = "codex"
    codex_home: Path


@dataclass(frozen=True)
class BackendUnavailable:
    """No producer proved the worker backend."""


def _seconds(key: str) -> float:
    from scripts.lib import conf

    return conf.read("staff").number(key)


def _wait_seconds(key: str) -> float:
    from scripts.agents import worker_lifecycle

    remaining = worker_lifecycle.effective_deadline() - time.monotonic()
    if remaining <= 0:
        raise worker_lifecycle.OperationDeadlineExpired("staff operation deadline expired")
    return min(_seconds(key), remaining)


def native_id(value: str) -> StaffId:
    """Validate an identity supplied by Claude or Codex, without assigning one."""
    try:
        if str(UUID(value)) != value:
            raise ValueError("noncanonical runtime id")
    except ValueError as error:
        raise StaffRefused(f"invalid native runtime id: {value!r}") from error
    return StaffId(value)


STAFF_ROOT = StaffRoot()
BACKEND_UNAVAILABLE = BackendUnavailable()


def _valid_id(value: str) -> bool:
    return staff_record.valid_staff_id(value)


def caller_identity() -> str:
    """Read the caller's exported session identity."""
    return os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")


def lead_identity(environment: Mapping[str, str] = os.environ, record: StaffSnapshot | None = None) -> str:
    """Use the Codex thread of a producer, showrunner or unit. Every other caller keeps its Claude session."""
    if thread := environment.get("CODEX_THREAD_ID", ""):
        try:
            row = (local_snapshot() if record is None else record).by_current_session(thread)
        except StaffUnreadable:
            row = None
        if row is not None and base_kind(row.kind) in ("producer", "showrunner", "unit"):
            return thread
    return environment.get("CLAUDE_CODE_SESSION_ID", "")


def runtime_id(pid: int | None = None) -> str:
    """Read the exact Claude registry pid, or the caller's Codex runtime identity."""
    import subprocess
    from scripts.agents import worker_lifecycle
    from scripts.message import session_records as sessions

    if pid is None and (thread := os.environ.get("CODEX_THREAD_ID", "")):
        try:
            return str(native_id(thread))
        except StaffRefused:
            return ""
    current = os.getpid() if pid is None else pid
    for depth in range(32):
        del depth
        started = sessions.process_start(current)
        if not started:
            return ""
        path = sessions.sessions_dir() / f"{current}.json"
        if path.exists():
            record = sessions.read_session(path)
            if (not isinstance(record, sessions.UnreadableSessionRecord)
                    and record["pid"] == current and sessions.running_session(record)
                    and sessions.process_start(current) == started):
                return str(native_id(record["sessionId"]))
        if pid is not None or current <= 1:
            return ""
        try:
            process_parent = cast(Callable[[int], int], import_module("scripts.agents.pane_record").process_parent)
            current = process_parent(current)
        except worker_lifecycle.OperationDeadlineExpired:
            raise
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return ""
    return ""

_Result = TypeVar("_Result")


class StaffUnreadable(OSError):
    """The staff record could not be read or safely written."""


class StaffUnreachable(StaffUnreadable):
    """The staff owner machine did not answer over ssh."""

    def __init__(self, machine: str) -> None:
        super().__init__(f"{machine} not reached")
        self.machine: str = machine


class StaffAbsent(StaffUnreadable):
    """No staff record exists yet; a first seed may create it."""


class RetiredUnitRemovalUnconfirmed(StaffUnreadable):
    """The caller did not receive a confirmed removal result."""

    def __init__(self) -> None:
        super().__init__("retired record removal result is not confirmed")


class StaffRefused(Exception):
    """A requested change would break the staff rules."""

    def __init__(self, *args: object, holder: str = "", slot_key: str = "") -> None:
        super().__init__(*args)
        # The process that holds a busy row, as "pid N: command"; empty when unknown.
        self.holder: str = holder
        self.slot_key: str = slot_key


class StaffSlotBusy(StaffRefused):
    """Another operation holds the member slot."""


DOCUMENT_JOB_STAFF_HELP = "Run `~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py show --live` to check the current staff rows."
DOCUMENT_JOB_CONTINUE_HELP = ("Run `~/.claude/scripts/direct/assign.sh --role <designer or reviewer> --request-id <request ID>` "
                              "to continue the job.")
DOCUMENT_ROLE_HELP = ("Use /designer <document> for a design and /reviewer <document> for a document review. "
                      "See ~/.claude/docs/direct/ad_hoc_design_roles.md for options.")


class UpkeepRowBusy(StaffSlotBusy):
    """Herdr upkeep did not release the row within the wait time."""


class StaffNotFound(LookupError):
    """A requested member does not exist."""

    def __init__(self, staff_id: StaffId) -> None:
        self.staff_id: StaffId = staff_id
        super().__init__(f"staff member not found: {staff_id}")


@dataclass(frozen=True)
class WorkerName:
    """A launcher-safe name; assignment and holder are read from worker records."""

    value: str

    @classmethod
    def parse(cls, name: str) -> WorkerName:
        if re.fullmatch(r"[A-Za-z0-9._-]+", name) and name not in (".", ".."):
            return cls(name)
        raise StaffRefused(f"invalid worker name: {name!r}; expected launcher name characters")


def _unknown_fields(value: dict[str, object], known: set[str]) -> dict[str, object]:
    return {key: item for key, item in value.items() if key not in known}


def _location(machine: str, path: Path) -> None:
    if not machine or machine != machine.strip() or not path.is_absolute():
        raise StaffRefused("a staff location requires a machine name and an absolute path")


@dataclass(frozen=True)
class PresentWorktree:
    machine: str
    path: Path
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        _location(self.machine, self.path)


@dataclass(frozen=True)
class RetirementCheckoutClaim:
    token: str
    machine: str
    path: Path
    recorded_path: Path

    def to_json(self) -> dict[str, str]:
        return {"token": self.token, "machine": self.machine, "path": str(self.path),
                "recorded_path": str(self.recorded_path)}


@dataclass(frozen=True)
class ShowrunnerRetirementReceipt:
    token: str
    machine: str
    test_names: tuple[str, ...] = ()

    def to_json(self) -> dict[str, object]:
        fields: dict[str, object] = {"token": self.token, "showrunner_machine": self.machine}
        if self.test_names:
            fields["test_names"] = list(self.test_names)
        return fields

    def matches(self, token: str, machine: str) -> bool:
        return self.token == token and self.machine == machine


@dataclass(frozen=True)
class RetiredUnitCopyCleanup:
    token: str
    machine: str
    members: tuple[StaffId, ...]
    sessions: tuple[StaffId, ...]
    parent: StaffId

    @property
    def reserved_ids(self) -> frozenset[StaffId]:
        return frozenset((*self.members, *self.sessions))

    def to_json(self) -> dict[str, object]:
        return {"token": self.token, "copy_machine": self.machine, "members": list(self.members),
                "sessions": list(self.sessions), "parent": self.parent}


# Older receipts carry only the token.
RetirementCleanupReceipt = RetirementCheckoutClaim | ShowrunnerRetirementReceipt | RetiredUnitCopyCleanup | str


@dataclass(frozen=True)
class ParkedBranch:
    """The branch retained when a unit removes its worktree."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or any(character.isspace() for character in self.value):
            raise StaffRefused(f"invalid parked branch: {self.value!r}")


@dataclass(frozen=True)
class BranchUnrecorded:
    """The removed location has no retained branch."""


@dataclass(frozen=True)
class RemovedWorktree:
    machine: str
    path: Path
    branch: ParkedBranch | BranchUnrecorded = field(default_factory=BranchUnrecorded)
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        _location(self.machine, self.path)


@dataclass(frozen=True)
class WorktreeUnfilled:
    """The transitional record has no worktree fact yet."""


def worktree_machine(row: StaffRow) -> str:
    if isinstance(row.worktree, (PresentWorktree, RemovedWorktree)):
        return row.worktree.machine
    return ""


def member_machine(row: StaffRow) -> str:
    """Read the machine recorded for this member."""
    if isinstance(row.launch_folder, SessionLaunchFolder):
        return row.launch_folder.machine
    worktree = worktree_machine(row)
    if worktree:
        return worktree
    return row.doc.machine if isinstance(row.doc, (LiveDoc, WrappedDoc)) else ""


@dataclass(frozen=True)
class SessionLaunchFolder:
    """The machine and folder where a standalone session starts."""

    machine: str
    path: Path
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        _location(self.machine, self.path)

    def to_json(self) -> dict[str, object]:
        return {**self.unknown_fields, "machine": self.machine, "path": str(self.path)}

    @classmethod
    def from_json(cls, value: object) -> SessionLaunchFolder:
        match value:
            case {"machine": str() as machine, "path": str() as path}:
                fields = cast(dict[str, object], value)
                try:
                    return cls(machine, Path(path), unknown_fields=_unknown_fields(fields, {"machine", "path"}))
                except StaffRefused as error:
                    raise StaffUnreadable(str(error)) from error
            case _:
                raise StaffUnreadable("launch_folder requires a machine and path")


@dataclass(frozen=True)
class NoSessionLaunchFolder:
    """The row has no standalone session launch folder."""


@dataclass(frozen=True)
class LiveDoc:
    machine: str
    path: Path
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        _location(self.machine, self.path)


@dataclass(frozen=True)
class WrappedDoc:
    machine: str
    path: Path
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        _location(self.machine, self.path)


@dataclass(frozen=True)
class DocUnfilled:
    """The transitional record has no production document fact yet."""


@dataclass(frozen=True)
class ShowrunnerLog:
    """Name the log relative to the checkout that contains the staff document."""

    path: Path

    def __post_init__(self) -> None:
        if not self.path.parts or self.path.is_absolute() or ".." in self.path.parts:
            raise StaffRefused("showrunner_log must name a file relative to the showrunner folder")


@dataclass(frozen=True)
class ShowrunnerLogUnfilled:
    """The staff row has no log path."""


SHOWRUNNER_LOG_UNFILLED = ShowrunnerLogUnfilled()


def _keep_location_fields[Location: PresentWorktree | RemovedWorktree | LiveDoc | WrappedDoc](
    new: Location,
    current: PresentWorktree | RemovedWorktree | LiveDoc | WrappedDoc | WorktreeUnfilled | DocUnfilled,
) -> Location:
    if isinstance(current, (WorktreeUnfilled, DocUnfilled)):
        return new
    return replace(new, unknown_fields=current.unknown_fields)


WORKTREE_UNFILLED = WorktreeUnfilled()
DOC_UNFILLED = DocUnfilled()


@dataclass(frozen=True)
class Active:
    """The staff row has no hold record."""


@dataclass(frozen=True)
class HoldRecord:
    since: str
    by: str
    why: str
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    def to_json(self) -> dict[str, object]:
        return {**self.unknown_fields, "since": self.since, "by": self.by, "why": self.why}

    @classmethod
    def from_json(cls, value: object) -> Self:
        if not isinstance(value, dict):
            raise StaffUnreadable(f"{cls.__name__.lower()} must contain since, by and why")
        fields = cast(dict[str, object], value)
        required = {"since", "by", "why"}
        if not required <= fields.keys() or not all(isinstance(fields[key], str) for key in required):
            raise StaffUnreadable(f"{cls.__name__.lower()} must contain since, by and why as strings")
        return cls(cast(str, fields["since"]), cast(str, fields["by"]), cast(str, fields["why"]),
                   unknown_fields=_unknown_fields(fields, required))


@dataclass(frozen=True)
class Paused(HoldRecord):
    """The director holds at its prompt."""

    keep_workers: bool = False

    def resume_key(self, identity: StaffId) -> str:
        return f"agents-resume:{identity}:{self.since}"

    @override
    def to_json(self) -> dict[str, object]:
        fields = super().to_json()
        if self.keep_workers:
            fields["keep_workers"] = True
        return fields

    @classmethod
    @override
    def from_json(cls, value: object) -> Self:
        hold = super().from_json(value)
        unknown = hold.unknown_fields.copy()
        keep_workers = unknown.pop("keep_workers", False)
        if not isinstance(keep_workers, bool):
            raise StaffUnreadable("paused keep_workers must be a boolean")
        return replace(hold, keep_workers=keep_workers, unknown_fields=unknown)


@dataclass(frozen=True)
class NoPendingResume:
    """The director has no continuation to recover."""


@dataclass(frozen=True)
class ResumePending:
    key: str
    original_pause: Paused

    def to_json(self) -> dict[str, object]:
        return {"key": self.key, "original_pause": self.original_pause.to_json()}

    @classmethod
    def from_json(cls, value: object) -> ResumePending:
        if not isinstance(value, dict):
            raise StaffUnreadable("pending resume must be an object")
        fields = cast(dict[str, object], value)
        key = fields.get("key")
        if not isinstance(key, str) or not key:
            raise StaffUnreadable("pending resume requires a key")
        return cls(key, Paused.from_json(fields.get("original_pause")))


@dataclass(frozen=True)
class Exited(HoldRecord):
    """The director and workers have an exit request."""


@dataclass(frozen=True)
class SessionProcessGeneration:
    """The PID and OS start identity of a live native process."""

    pid: int
    start: str


@dataclass(frozen=True)
class ProvedSessionStart:
    """A native hook identifies the process and its staff row."""

    staff_id: StaffId
    native_id: StaffId
    process_generation: SessionProcessGeneration
    producer_family: NativeFamily | Literal["unproved"] = "unproved"


@dataclass(frozen=True)
class OpenRun:
    path: Path


@dataclass(frozen=True)
class NoRun:
    """The member has no open run."""


@dataclass(frozen=True)
class RetiredProducer:
    """Read the saved profile of a legacy retired producer."""

    profile: str


PriorityRevision = NewType("PriorityRevision", str)


class LegacyTopPriority(StrEnum):
    UNVERSIONED = "legacy"


def read_priority_revision(value: object) -> PriorityRevision | LegacyTopPriority:
    if value == LegacyTopPriority.UNVERSIONED:
        return LegacyTopPriority.UNVERSIONED
    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value):
        return PriorityRevision(value)
    raise StaffRefused("invalid top priority revision")


@dataclass(frozen=True)
class TopItem:
    """The List item number that a producer names as its top priority."""

    number: int
    revision: PriorityRevision | LegacyTopPriority = LegacyTopPriority.UNVERSIONED

    def next_assignment(self) -> TopItem:
        return TopItem(self.number, PriorityRevision(uuid4().hex))


@dataclass(frozen=True)
class NoTopItem:
    """The producer names no top priority item."""


LEGACY_PRODUCER_MARK = "retired_producer"


@dataclass(frozen=True)
class ProducerClone:
    source: StaffId


@dataclass(frozen=True)
class NotAClone:
    """The row has no clone source."""


@dataclass(frozen=True)
class CodeMode:
    """The unit runs in Code Mode, which a normal launch cannot resume."""


@dataclass(frozen=True)
class NoCodeMode:
    """The unit runs with the normal tools."""


class UnchangedCodeMode(Enum):
    """A switch keeps the Code Mode mark of the row."""

    CURRENT = "current"


@dataclass(frozen=True)
class PriorityRequestKey:
    """Identify one priority request with the key of its words delivery."""

    value: str = field(repr=False)

    @classmethod
    def read(cls, value: object) -> PriorityRequestKey:
        if not isinstance(value, str) or re.fullmatch(r"review:[0-9a-f]{64}", value) is None:
            raise StaffRefused("invalid priority request key")
        return cls(value)


class PriorityRequestOutcome(StrEnum):
    SAVED = "saved"
    NOT_SAVED = "not_saved"


@dataclass(frozen=True)
class ApplyPriorityRequest:
    producer: StaffId
    item: TopItem
    keep_revision: bool = False


class RefuseUnappliedPriority(Enum):
    REQUEST = "refuse an unapplied priority request"


@dataclass(frozen=True)
class RecordedOwnership:
    generation: int
    family: NativeFamily
    host: str
    fenced: bool = False

    def to_json(self) -> dict[str, object]:
        return {"owner_generation": self.generation, "family": self.family, "host": self.host,
                **({"owner_fence": True} if self.fenced else {})}


@dataclass(frozen=True)
class LegacyOwnership:
    """The member uses its existing route."""


# These live rows hold a recorded owner during a profile switch.
# A live producer, showrunner or unit also keeps its recorded owner after a start on Codex.
# A switch ends with LegacyOwnership. After it, `member_family` reads the program from the account home.
LIVE_SWITCH_KINDS: tuple[Kind, ...] = ("producer", "showrunner", "unit", "worker")


OWNERSHIP_FIELDS = ("owner_generation", "family", "host", "owner_fence")


def _read_ownership(fields: Mapping[str, object]) -> RecordedOwnership | LegacyOwnership:
    generation, family, host, fenced = (fields.get(key) for key in OWNERSHIP_FIELDS)
    if (type(generation) is int and generation > 0 and isinstance(host, str) and host
            and (family == "claude" or family == "codex") and (fenced is None or isinstance(fenced, bool))):
        return RecordedOwnership(generation, cast(NativeFamily, family), host, fenced is True)
    return LegacyOwnership()


@dataclass(frozen=True)
class NoDeliveryGeneration:
    """The member holds no delivery duty."""


def _read_delivery_generation(fields: Mapping[str, object], name: str) -> int | NoDeliveryGeneration:
    if "delivery_generation" not in fields:
        return NoDeliveryGeneration()
    generation = fields["delivery_generation"]
    if type(generation) is not int or generation < 1:
        raise StaffUnreadable(f"{name}: delivery_generation must be an integer of 1 or more")
    return generation


@dataclass(frozen=True)
class OwnerReceipt:
    staff_id: StaffId
    native_session: StaffId
    family: NativeFamily
    host: str
    started_at: datetime
    unit_process: UnitProcess | None = None

    def to_json(self) -> dict[str, object]:
        return {"staff_id": self.staff_id, "native_session": self.native_session, "family": self.family,
                "host": self.host, "started_at": self.started_at.isoformat(),
                **({"unit_process": self.unit_process.encode()} if self.unit_process is not None else {})}

    @classmethod
    def from_json(cls, value: object) -> OwnerReceipt:
        if not isinstance(value, dict):
            raise StaffUnreadable("invalid owner receipt")
        fields = cast(dict[str, object], value)
        identity, session, family, host, date = (
            fields.get(key) for key in ("staff_id", "native_session", "family", "host", "started_at"))
        if (not isinstance(identity, str) or not identity or not isinstance(session, str) or not session
                or not isinstance(family, str) or family not in ("claude", "codex")
                or not isinstance(host, str) or not host or not isinstance(date, str)):
            raise StaffUnreadable("invalid owner receipt")
        try:
            started_at = datetime.fromisoformat(date)
        except ValueError as error:
            raise StaffUnreadable("invalid owner receipt date") from error
        if started_at.utcoffset() is None:
            raise StaffUnreadable("invalid owner receipt date")
        return cls(StaffId(identity), StaffId(session), family, host, started_at,
                   UnitProcess.decode(fields.get("unit_process", "")))


@dataclass(frozen=True)
class DocumentJobBinding:
    job_id: str
    role: DocumentJobRole
    generation: int
    live_worker: bool = field(default=False, kw_only=True)

    def to_json(self) -> dict[str, object]:
        return {"job_id": self.job_id, "role": self.role, "owner_generation": self.generation,
                **({"live_worker": True} if self.live_worker else {})}

    @classmethod
    def from_json(cls, value: object) -> DocumentJobBinding:
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            job, role, generation = (fields.get(key) for key in ("job_id", "role", "owner_generation"))
            live_worker = fields.get("live_worker", False)
            if (isinstance(job, str) and job and role in ("designer", "reviewer")
                    and isinstance(live_worker, bool)
                    and isinstance(generation, int) and type(generation) is int and generation > 0):
                return cls(job, role, generation, live_worker=live_worker)
        raise StaffUnreadable("invalid document job binding")


@dataclass(frozen=True)
class NoDocumentJob:
    """The staff row has no document job binding."""


@dataclass(frozen=True)
class UndatedDeliveryReceipt:
    """An earlier receipt carries no acceptance time."""


def _read_delivery_receipts(value: object) -> tuple[dict[str, datetime | UndatedDeliveryReceipt], dict[str, datetime]]:
    if not isinstance(value, list):
        raise StaffUnreadable("invalid delivery receipts")
    receipts: dict[str, datetime | UndatedDeliveryReceipt] = {}
    settlements: dict[str, datetime] = {}
    for item in cast(list[object], value):
        if isinstance(item, str):
            receipts[item] = UndatedDeliveryReceipt()
            continue
        if not isinstance(item, dict):
            raise StaffUnreadable("invalid delivery receipt")
        fields = cast(dict[str, object], item)
        delivery_id, date = fields.get("id"), fields.get("accepted_at")
        if not isinstance(delivery_id, str) or not isinstance(date, str):
            raise StaffUnreadable("invalid delivery receipt")
        accepted_at = datetime.fromisoformat(date)
        if accepted_at.utcoffset() is None:
            raise StaffUnreadable("invalid delivery receipt date")
        receipts[delivery_id] = accepted_at
        if "settled_at" in fields:
            raw = fields["settled_at"]
            if not isinstance(raw, str):
                raise StaffUnreadable("invalid delivery settlement date")
            settled_at = datetime.fromisoformat(raw)
            if settled_at.utcoffset() is None or settled_at < accepted_at:
                raise StaffUnreadable("invalid delivery settlement date")
            settlements[delivery_id] = settled_at
    return receipts, settlements


class DeliveryPhase(StrEnum):
    PREPARED = "prepared"
    STARTED = "started"


class DeliveryStartRetention(StrEnum):
    EXPIRE_UNPROVED = "expire-unproved"
    KEEP_UNPROVED = "keep-unproved"


type DeliveryProof = Literal["accepted", "rejected"]


@dataclass(frozen=True)
class UndatedDeliveryProof:
    """The attempt has no saved proof time."""


@dataclass(frozen=True)
class UndatedDeliveryStart:
    """The attempt has no saved start time."""


@dataclass(frozen=True)
class PendingDelivery:
    token: str
    generation: int
    phase: DeliveryPhase
    proof: DeliveryProof | Literal["unproved"] = "unproved"
    proof_at: datetime | UndatedDeliveryProof = UndatedDeliveryProof()
    started_at: datetime | UndatedDeliveryStart = field(default_factory=UndatedDeliveryStart, kw_only=True)
    retention: DeliveryStartRetention = field(default=DeliveryStartRetention.EXPIRE_UNPROVED, kw_only=True)

    def to_json(self) -> dict[str, str | int]:
        fields: dict[str, str | int] = {
            "token": self.token, "owner_generation": self.generation, "phase": self.phase, "proof": self.proof}
        if not isinstance(self.proof_at, UndatedDeliveryProof):
            fields["proof_at"] = self.proof_at.isoformat()
        if not isinstance(self.started_at, UndatedDeliveryStart):
            fields["started_at"] = self.started_at.isoformat()
        if self.retention is DeliveryStartRetention.KEEP_UNPROVED:
            fields["start_retention"] = self.retention
        return fields

    def matches(self, other: PendingDelivery) -> bool:
        return (self.token, self.generation) == (other.token, other.generation)

    @classmethod
    def from_json(cls, value: object) -> PendingDelivery:
        if not isinstance(value, dict):
            raise StaffUnreadable("invalid pending delivery")
        fields = cast(dict[str, object], value)
        token, generation = fields.get("token"), fields.get("owner_generation")
        phase = fields.get("phase", DeliveryPhase.STARTED)
        proof = fields.get("proof", "unproved")
        if (not isinstance(token, str) or not token or type(generation) is not int or generation < 1
                or not isinstance(phase, str) or phase not in (DeliveryPhase.PREPARED, DeliveryPhase.STARTED)
                or not isinstance(proof, str) or proof not in ("unproved", "accepted", "rejected")
                or (phase == DeliveryPhase.PREPARED and proof != "unproved")):
            raise StaffUnreadable("invalid pending delivery")
        proof_at = fields.get("proof_at")
        raw_retention = fields.get("start_retention", DeliveryStartRetention.EXPIRE_UNPROVED)
        if raw_retention not in tuple(DeliveryStartRetention):
            raise StaffUnreadable("invalid delivery start retention")
        retention = DeliveryStartRetention(cast(str, raw_retention))
        started_at = fields.get("started_at")
        start: datetime | UndatedDeliveryStart = UndatedDeliveryStart()
        if started_at is not None:
            if not isinstance(started_at, str) or phase != DeliveryPhase.STARTED:
                raise StaffUnreadable("invalid pending delivery start time")
            start = datetime.fromisoformat(started_at)
            if start.utcoffset() is None:
                raise StaffUnreadable("invalid pending delivery start time")
        if proof_at is None:
            return cls(token, generation, DeliveryPhase(phase), proof, started_at=start, retention=retention)
        if not isinstance(proof_at, str) or proof == "unproved":
            raise StaffUnreadable("invalid pending delivery proof time")
        stamp = datetime.fromisoformat(proof_at)
        if stamp.utcoffset() is None:
            raise StaffUnreadable("invalid pending delivery proof time")
        return cls(token, generation, DeliveryPhase(phase), proof, stamp, started_at=start, retention=retention)


@dataclass(frozen=True)
class StaffRow:
    id: StaffId
    kind: Kind
    name: str
    parent: ReportsTo | StaffRoot
    current_session: StaffId = field(kw_only=True)

    worktree: PresentWorktree | RemovedWorktree | WorktreeUnfilled = field(default_factory=WorktreeUnfilled)
    doc: LiveDoc | WrappedDoc | DocUnfilled = field(default_factory=DocUnfilled)
    showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = field(default=SHOWRUNNER_LOG_UNFILLED, kw_only=True)

    paused: Paused | Active = field(default_factory=Active)
    exited: Exited | Active = field(default_factory=Active)
    role: KnownWorkerRole | WorkerRoleUnknown = field(default_factory=WorkerRoleUnknown, kw_only=True)
    home: SessionHome | HomeUnknown = field(default_factory=HomeUnknown, kw_only=True)
    launch_folder: SessionLaunchFolder | NoSessionLaunchFolder = field(default_factory=NoSessionLaunchFolder, kw_only=True)
    run: OpenRun | NoRun = field(default_factory=NoRun, kw_only=True)
    unit_type: UnitDetails | NotUnit = field(default_factory=NotUnit, kw_only=True)
    retirement: RetiredProducer | Active = field(default_factory=Active, kw_only=True)
    top_item: TopItem | NoTopItem = field(default_factory=NoTopItem, kw_only=True)
    resume_pending: ResumePending | NoPendingResume = field(default_factory=NoPendingResume, kw_only=True)
    clone_of: ProducerClone | NotAClone = field(default_factory=NotAClone, kw_only=True)
    code_mode: CodeMode | NoCodeMode = field(default_factory=NoCodeMode, kw_only=True)
    duties: tuple[Duty, ...] = field(default=(), kw_only=True)
    unknown_duties: tuple[str, ...] = field(default=(), kw_only=True)
    # Only _publish_delivery_generations gives this number to a row.
    delivery_generation: int | NoDeliveryGeneration = field(default_factory=NoDeliveryGeneration, kw_only=True)
    former_names: tuple[str, ...] = field(default=(), kw_only=True)
    ownership: RecordedOwnership | LegacyOwnership = field(default_factory=LegacyOwnership, kw_only=True)
    owner_receipts: tuple[OwnerReceipt, ...] = field(default=(), kw_only=True)
    job_binding: DocumentJobBinding | NoDocumentJob = field(default_factory=NoDocumentJob, kw_only=True)
    delivery_receipts: Mapping[str, datetime | UndatedDeliveryReceipt] = field(
        default_factory=lambda: dict[str, datetime | UndatedDeliveryReceipt](), kw_only=True, hash=False)
    delivery_settlements: Mapping[str, datetime] = field(
        default_factory=lambda: dict[str, datetime](), kw_only=True, hash=False)
    pending_deliveries: Mapping[str, PendingDelivery] = field(
        default_factory=lambda: dict[str, PendingDelivery](), kw_only=True, hash=False)
    unknown_fields: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)

    @property
    def awaits_legacy_removal(self) -> bool:
        """Keep an old producer record available for removal."""
        return base_kind(self.kind) == "producer" and (
            isinstance(self.retirement, RetiredProducer) or LEGACY_PRODUCER_MARK in self.unknown_fields)

    def reports_to(self, identity: StaffId) -> bool:
        return self.parent == ReportsTo(identity)

    @property
    def is_live_document_worker(self) -> bool:
        return self.kind == "worker" and isinstance(self.job_binding, DocumentJobBinding) and self.job_binding.live_worker

    @property
    def is_document_worker(self) -> bool:
        return self.is_live_document_worker or self.kind == "test_worker" and isinstance(self.job_binding, DocumentJobBinding)

    @property
    def mailbox_owner(self) -> MailboxOwner | UnknownMailboxOwner:
        """Read the optional `mailbox` field. A row without the field keeps its mail with send.py."""
        if "mailbox" not in self.unknown_fields:
            return MailboxOwner.SEND_PY
        value = self.unknown_fields["mailbox"]
        return MailboxOwner.CARGO_COURIER if value == MailboxOwner.CARGO_COURIER else UnknownMailboxOwner(value)

    @property
    def current_and_former_names(self) -> tuple[str, ...]:
        return (self.name, *self.former_names)

    def to_json(self) -> dict[str, object]:
        value: dict[str, object] = {**self.unknown_fields, "id": self.id, "kind": self.kind, "name": self.name, "parent": self.parent.id if isinstance(self.parent, ReportsTo) else None, "current_session": self.current_session}
        _ = value.pop("unit_type", None)
        role = base_kind(self.kind)
        if role == "unit":
            if not isinstance(self.unit_type, UnitDetails) or self.unit_type.value not in UNIT_TYPES:
                raise StaffRefused("unit requires valid unit_type details")
            value["unit_type"] = self.unit_type.value
        if isinstance(self.role, KnownWorkerRole):
            value["role"] = self.role.value
        if isinstance(self.run, OpenRun):
            value["run"] = str(self.run.path)
        if isinstance(self.home, SessionHome):
            value["home"] = str(self.home.path)
        if isinstance(self.launch_folder, SessionLaunchFolder):
            value["launch_folder"] = self.launch_folder.to_json()
        if not isinstance(self.worktree, WorktreeUnfilled):
            value["worktree"] = {**self.worktree.unknown_fields, "machine": self.worktree.machine, "path": str(self.worktree.path),
                                 "state": "present" if isinstance(self.worktree, PresentWorktree) else "removed"}
        if isinstance(self.worktree, RemovedWorktree) and isinstance(self.worktree.branch, ParkedBranch):
            location = cast(dict[str, object], value["worktree"])
            location["branch"] = self.worktree.branch.value
        if not isinstance(self.doc, DocUnfilled):
            value["doc"] = {**self.doc.unknown_fields, "machine": self.doc.machine, "path": str(self.doc.path),
                            "state": "live" if isinstance(self.doc, LiveDoc) else "wrapped"}
        if isinstance(self.showrunner_log, ShowrunnerLog):
            if role != "showrunner":
                raise StaffRefused(f"{self.kind} cannot hold showrunner_log")
            value["showrunner_log"] = self.showrunner_log.path.as_posix()
        if isinstance(self.paused, Paused):
            value["paused"] = self.paused.to_json()
        if isinstance(self.exited, Exited):
            value["exited"] = self.exited.to_json()
        if isinstance(self.resume_pending, ResumePending):
            value["resume_pending"] = self.resume_pending.to_json()
        if isinstance(self.retirement, RetiredProducer):
            value[LEGACY_PRODUCER_MARK] = self.retirement.profile
        if isinstance(self.top_item, TopItem):
            value["top_item"] = self.top_item.number
            if self.top_item.revision is not LegacyTopPriority.UNVERSIONED:
                value["top_item_revision"] = self.top_item.revision
        if isinstance(self.clone_of, ProducerClone):
            value["clone_of"] = self.clone_of.source
        if isinstance(self.code_mode, CodeMode):
            if role not in {"unit", "showrunner"}:
                raise StaffRefused(f"{self.kind} cannot hold code_mode")
            value["code_mode"] = True
        if self.duties or self.unknown_duties:
            value["duties"] = [*(duty.value for duty in self.duties), *self.unknown_duties]
        if isinstance(self.delivery_generation, int):
            value["delivery_generation"] = self.delivery_generation
        if self.former_names:
            value["former_names"] = list(self.former_names)
        if isinstance(self.ownership, RecordedOwnership):
            value.update(self.ownership.to_json())
        if self.owner_receipts:
            value["owner_receipts"] = [receipt.to_json() for receipt in self.owner_receipts]
        if isinstance(self.job_binding, DocumentJobBinding):
            value["job_binding"] = self.job_binding.to_json()
        if self.delivery_receipts:
            value["delivery_ids"] = [
                delivery_id if isinstance(date, UndatedDeliveryReceipt)
                else {"id": delivery_id, "accepted_at": date.isoformat(), **(
                    {"settled_at": settled.isoformat()} if (settled := self.delivery_settlements.get(delivery_id)) else {})}
                for delivery_id, date in self.delivery_receipts.items()
            ]
        if self.pending_deliveries:
            value["pending_deliveries"] = {key: pending.to_json() for key, pending in self.pending_deliveries.items()}
        return value

    @classmethod
    def from_json(cls, value: object) -> StaffRow:
        try:
            checked = staff_record.staff_row_fields(value)
        except ValueError as error:
            raise StaffUnreadable(str(error)) from error
        fields = cast(dict[str, object], value)
        staff_id, kind, name, parent = checked["id"], checked["kind"], checked["name"], checked["parent"]
        unit_type = UnitDetails(checked.get("unit_type", "direct")) if base_kind(kind) == "unit" else NotUnit()
        current = checked.get("current_session", staff_id)
        run = checked.get("run")
        role, home = fields.get("role"), fields.get("home")
        parsed_role = (KnownWorkerRole(role)
                       if isinstance(role, str) and role in WORKER_ROLES else WorkerRoleUnknown())
        parsed_home = SessionHome(Path(home)) if isinstance(home, str) and Path(home).is_absolute() else HomeUnknown()
        known_fields = {"id", "kind", "name", "parent", "current_session", "worktree", "doc", "paused", "exited", "run", "unit_type"}
        known_fields.update(("top_item", "top_item_revision", "priority_generation", "resume_pending", "former_names"))
        known_fields.update(("duties", "delivery_generation"))
        raw_duties = fields.get("duties", [])
        if not isinstance(raw_duties, list):
            raise StaffUnreadable(f"{name}: duties must be a list")
        duties: list[Duty] = []
        unknown_duties: list[str] = []
        for duty_name in cast(list[object], raw_duties):
            if not isinstance(duty_name, str):
                raise StaffUnreadable(f"{name}: duties must be a list of strings")
            try:
                duties.append(Duty(duty_name))
            except ValueError:
                unknown_duties.append(duty_name)
        retirement: RetiredProducer | Active = Active()
        profile = fields.get(LEGACY_PRODUCER_MARK)
        if base_kind(kind) == "producer" and isinstance(profile, str) and profile:
            retirement = RetiredProducer(profile)
            known_fields.add(LEGACY_PRODUCER_MARK)
        top_item: TopItem | NoTopItem = NoTopItem()
        if "top_item" in fields:
            revision = read_priority_revision(fields.get("top_item_revision", LegacyTopPriority.UNVERSIONED))
            top_item = TopItem(cast(int, fields["top_item"]), revision)
        clone_of: ProducerClone | NotAClone = NotAClone()
        if "clone_of" in fields:
            clone_of = ProducerClone(StaffId(cast(str, fields["clone_of"])))
            known_fields.add("clone_of")
        code_mode: CodeMode | NoCodeMode = NoCodeMode()
        if "code_mode" in fields:
            code_mode = CodeMode()
            known_fields.add("code_mode")
        invalid: list[str] = []
        for key, fact in (("role", parsed_role), ("home", parsed_home)):
            if isinstance(fact, (KnownWorkerRole, SessionHome)):
                known_fields.add(key)
            elif key in fields:
                invalid.append(key)
        if invalid:
            # _clean_parse finds this print from the data; a new parse print must update it too.
            print(f"anomaly: {staff_id}: unknown staff fields: {', '.join(invalid)}", file=sys.stderr)
        worktree, doc = _row_locations(fields)
        showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED
        if "showrunner_log" in fields:
            showrunner_log = ShowrunnerLog(Path(cast(str, fields["showrunner_log"])))
            known_fields.add("showrunner_log")
        launch_folder: SessionLaunchFolder | NoSessionLaunchFolder = NoSessionLaunchFolder()
        if kind == "session":
            launch_folder = SessionLaunchFolder.from_json(fields.get("launch_folder"))
            known_fields.add("launch_folder")
        ownership: RecordedOwnership | LegacyOwnership = LegacyOwnership()
        receipts: tuple[OwnerReceipt, ...] = ()
        binding: DocumentJobBinding | NoDocumentJob = NoDocumentJob()
        deliveries: dict[str, datetime | UndatedDeliveryReceipt] = {}
        settlements: dict[str, datetime] = {}
        pending_deliveries: dict[str, PendingDelivery] = {}
        if is_test_kind(kind) or (kind in LIVE_SWITCH_KINDS and "job_binding" not in fields):
            ownership = _read_ownership(fields)
            if isinstance(ownership, RecordedOwnership):
                known_fields.update(OWNERSHIP_FIELDS)
        if is_test_kind(kind):
            known_fields.update(("owner_receipts", "delivery_ids", "pending_deliveries"))
            try:
                raw_receipts = cast(list[object], fields.get("owner_receipts", []))
                receipts = tuple(OwnerReceipt.from_json(item) for item in raw_receipts)
                deliveries, settlements = _read_delivery_receipts(fields.get("delivery_ids", []))
                pending = fields.get("pending_deliveries", {})
                if not isinstance(pending, dict):
                    raise StaffUnreadable(f"{staff_id}: invalid pending deliveries")
                pending_deliveries = {key: PendingDelivery.from_json(attempt)
                                      for key, attempt in cast(dict[str, object], pending).items()}
            except (TypeError, ValueError, KeyError) as error:
                raise StaffUnreadable(f"{staff_id}: invalid owner evidence") from error
        if "job_binding" in fields:
            job_ownership = _read_ownership(fields) if kind == "worker" else ownership
            if isinstance(job_ownership, RecordedOwnership):
                try:
                    binding = DocumentJobBinding.from_json(fields["job_binding"])
                except StaffUnreadable:
                    if is_test_kind(kind):
                        raise
                else:
                    known_fields.add("job_binding")
                    if kind == "worker" and binding.live_worker:
                        ownership = job_ownership
                        known_fields.update(OWNERSHIP_FIELDS)
        return cls(StaffId(staff_id), kind, name,
                   ReportsTo(StaffId(parent)) if isinstance(parent, str) else StaffRoot(), worktree, doc, current_session=StaffId(current),
                   role=parsed_role, home=parsed_home, launch_folder=launch_folder, unit_type=unit_type,
                   run=OpenRun(Path(run)) if isinstance(run, str) else NoRun(), top_item=top_item, retirement=retirement,
                   paused=Paused.from_json(fields["paused"]) if "paused" in fields else Active(),
                   exited=Exited.from_json(fields["exited"]) if "exited" in fields else Active(),
                   resume_pending=ResumePending.from_json(fields["resume_pending"])
                   if "resume_pending" in fields else NoPendingResume(),
                   clone_of=clone_of, showrunner_log=showrunner_log, code_mode=code_mode,
                   duties=tuple(duties), unknown_duties=tuple(unknown_duties),
                   delivery_generation=_read_delivery_generation(fields, name),
                   ownership=ownership, owner_receipts=receipts, job_binding=binding, delivery_receipts=deliveries,
                   delivery_settlements=settlements, pending_deliveries=pending_deliveries,
                   former_names=tuple(checked.get("former_names", ())), unknown_fields=_unknown_fields(fields, known_fields))


@dataclass(frozen=True)
class StaffOwner:
    row: StaffRow
    family: NativeFamily
    host: str
    generation: int

    @property
    def staff_id(self) -> StaffId:
        return self.row.id

    @property
    def native_session(self) -> StaffId:
        return self.row.current_session

    @property
    def native_address(self) -> str:
        prefix = "codex" if self.family == "codex" else "session"
        return f"{prefix}:{self.native_session}"

    @property
    def parent(self) -> ReportsTo | StaffRoot:
        return self.row.parent


@dataclass(frozen=True)
class LegacyOwner:
    row: StaffRow


@dataclass(frozen=True)
class OwnerFenced:
    owner: StaffOwner
    reason: str


@dataclass(frozen=True)
class OwnerStopped:
    owner: StaffOwner
    reason: str


@dataclass(frozen=True)
class OwnerUnproved:
    reason: str


type DocumentJobCaller = StaffRow | SessionCaller
type OwnerResolution = StaffOwner | LegacyOwner | OwnerFenced | OwnerStopped | OwnerUnproved


def _resolve_owner(row: StaffRow | None, reference: str) -> OwnerResolution:
    if row is None or row.awaits_legacy_removal:
        return OwnerUnproved(f"{reference}: no current staff owner")
    proof = row.ownership
    switch_fenced = row.kind in LIVE_SWITCH_KINDS and isinstance(proof, RecordedOwnership) and proof.fenced
    if not is_test_kind(row.kind) and not row.is_live_document_worker and not switch_fenced:
        return LegacyOwner(row)
    if isinstance(proof, LegacyOwnership):
        if any(key in row.unknown_fields for key in OWNERSHIP_FIELDS):
            return OwnerUnproved(f"{reference}: incomplete owner proof")
        return LegacyOwner(row)
    owner = StaffOwner(row, proof.family, proof.host, proof.generation)
    if proof.fenced:
        return OwnerFenced(owner, f"{reference}: owner transfer is fenced")
    if isinstance(row.exited, Exited):
        return OwnerStopped(owner, f"{reference}: owner is stopped")
    return owner


def resolve_owner(record: StaffSnapshot, staff_id: StaffId) -> OwnerResolution:
    """Read the ownership record for a fixed staff identity."""
    return _resolve_owner(record.by_id(staff_id), staff_id)


def resolve_native_owner(record: StaffSnapshot, native_session: str) -> OwnerResolution:
    """Read ownership only while it names this native session."""
    return _resolve_owner(record.by_current_session(native_session), native_session)


@dataclass(frozen=True)
class ActiveDocumentJob:
    binding: DocumentJobBinding
    owner: StaffOwner


def resolve_document_job(record: StaffSnapshot, native_session: str) -> ActiveDocumentJob | NoDocumentJob | OwnerUnproved:
    """Resolve the job only for the native owner that received it."""
    row = record.by_current_session(native_session)
    if (row is None or isinstance(row.job_binding, NoDocumentJob)
            or (row.kind != "test_worker" and not row.is_live_document_worker)):
        return NoDocumentJob()
    owner = _resolve_owner(row, native_session)
    if not isinstance(owner, StaffOwner) or owner.generation != row.job_binding.generation:
        return OwnerUnproved(f"{native_session}: document job ownership changed")
    return ActiveDocumentJob(row.job_binding, owner)


def unit_command(unit: StaffRow | UnitType) -> str:
    """Select the command from a row, or its launch type before native admission."""
    if isinstance(unit, StaffRow):
        if base_kind(unit.kind) != "unit" or not isinstance(unit.unit_type, UnitDetails):
            raise StaffRefused(f"{unit.kind} has no unit command")
        unit = unit.unit_type.value
    if unit not in UNIT_TYPES:
        raise StaffRefused("invalid unit_type")
    return f"/unit:{unit}"


def _row_locations(fields: dict[str, object]) -> tuple[PresentWorktree | RemovedWorktree | WorktreeUnfilled, LiveDoc | WrappedDoc | DocUnfilled]:
    worktree: PresentWorktree | RemovedWorktree | WorktreeUnfilled = WorktreeUnfilled()
    doc: LiveDoc | WrappedDoc | DocUnfilled = DocUnfilled()
    for key in ("worktree", "doc"):
        if key not in fields:
            continue
        location = cast(dict[str, object], fields[key])
        machine = cast(str, location["machine"])
        path = Path(cast(str, location["path"]))
        state = location["state"]
        known = {"machine", "path", "state"}
        if key == "worktree" and state == "removed":
            known.add("branch")
        unknown_fields = _unknown_fields(location, known)
        if key == "doc":
            factory = LiveDoc if state == "live" else WrappedDoc
            doc = factory(machine, path, unknown_fields=unknown_fields)
        elif state == "present":
            worktree = PresentWorktree(machine, path, unknown_fields=unknown_fields)
        else:
            branch = ParkedBranch(cast(str, location["branch"])) if "branch" in location else BranchUnrecorded()
            worktree = RemovedWorktree(machine, path, branch, unknown_fields=unknown_fields)
    return worktree, doc


@dataclass(frozen=True)
class CheckoutDocument:
    """A document identified by its repository and path within a checkout."""

    common_directory: Path
    relative_path: Path


@dataclass(frozen=True)
class OutsideGitCheckout:
    """The document has no checkout metadata."""


@dataclass(frozen=True)
class UnreadableGitCheckout:
    """Checkout metadata cannot identify the document safely."""

    path: Path
    reason: str


def _document_checkout(path: Path) -> CheckoutDocument | OutsideGitCheckout | UnreadableGitCheckout:
    """Read document identity from Git metadata without starting a process."""
    from scripts.lib import git_files  # Loaded here: a plain staff read needs no Git reader (L643).

    try:
        document = path.resolve()
        checkout = git_files.locate(next(folder for folder in document.parents if folder.is_dir()))
    except git_files.NotACheckout:
        return OutsideGitCheckout()
    except git_files.UnreadableGitFiles as error:
        return UnreadableGitCheckout(error.path, error.reason)
    except (OSError, RuntimeError) as error:
        return UnreadableGitCheckout(path, str(error))
    return CheckoutDocument(checkout.common_dir, document.relative_to(checkout.toplevel))


class UnresolvedStaffName(Enum):
    UNLISTED = "unlisted"
    AMBIGUOUS = "ambiguous"


# A page shows this in place of a staff id that has no staff row.
NAME_UNAVAILABLE = "Name unavailable"


class PublicationOutcome(StrEnum):
    COMMITTED = "committed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class StaffPublication:
    operation: UUID
    purpose: str


@dataclass(frozen=True)
class OrdinaryStaffWrite:
    """The write does not publish a managed location."""


ORDINARY_STAFF_WRITE = OrdinaryStaffWrite()


@dataclass(frozen=True)
class StaffPublicationReceipt:
    purpose: str
    outcome: PublicationOutcome


class StaffRecord(TypedDict, total=False):
    schema: Required[int]
    rows: Required[list[dict[str, object]]]
    pending_retire: list[StaffId]
    inputs: list[str]
    retirement_cleanup: dict[StaffId, object]
    retired_test_model_keys: list[str]
    priority_request_proofs: dict[str, PriorityRequestOutcome]
    completeness: StaffCompleteness
    publication_receipts: dict[str, list[str]]


@dataclass(frozen=True)
class StaffSnapshot:
    rows: tuple[StaffRow, ...]
    pending_retire: tuple[StaffId, ...] = ()
    inputs: tuple[str, ...] = field(default=(), compare=False)
    schema: int = field(default=2, compare=False)
    current_sessions_recorded: bool = field(default=True, compare=False)
    # True only when snapshot() reads the production record.
    production: bool = field(default=False, compare=False)
    # The session ids a caller already read. None reads the session registry at use.
    running_sessions: frozenset[str] | None = field(default=None, compare=False)
    retirement_cleanup: Mapping[StaffId, RetirementCleanupReceipt] = field(
        default_factory=lambda: dict[StaffId, RetirementCleanupReceipt](), kw_only=True)
    retired_test_model_keys: frozenset[str] = field(default=frozenset(), kw_only=True)

    retired_producers: tuple[StaffRow, ...] = field(default=(), kw_only=True)
    priority_request_proofs: Mapping[PriorityRequestKey, PriorityRequestOutcome] = field(
        default_factory=dict[PriorityRequestKey, PriorityRequestOutcome], kw_only=True, compare=False, repr=False)
    completeness: StaffCompleteness = field(default=StaffCompleteness.COMPLETE, kw_only=True)
    publication_receipts: Mapping[UUID, StaffPublicationReceipt] = field(
        default_factory=dict[UUID, StaffPublicationReceipt], kw_only=True)

    def __post_init__(self) -> None:
        retired = tuple(row for row in self.rows if row.awaits_legacy_removal)
        if retired:
            object.__setattr__(self, "rows", tuple(row for row in self.rows if not row.awaits_legacy_removal))
            object.__setattr__(self, "retired_producers", (*self.retired_producers, *retired))

    @property
    def all_rows(self) -> tuple[StaffRow, ...]:
        if self.retired_producers:
            return tuple(sorted((*self.rows, *self.retired_producers), key=lambda row: row.id))
        return self.rows

    def published_folders(self, machine: str) -> Iterator[Path]:
        yield from self.staff_homes(machine)
        yield from self.open_retirement_folders(machine)

    def staff_homes(self, machine: str) -> Iterator[Path]:
        for row in self.rows:
            for location in (row.worktree, row.launch_folder):
                if (isinstance(location, (PresentWorktree, SessionLaunchFolder))
                        and same_worktree_host(location.machine, machine)):
                    yield location.path

    def open_retirement_folders(self, machine: str) -> Iterator[Path]:
        for claim in self.retirement_cleanup.values():
            if isinstance(claim, RetirementCheckoutClaim) and same_worktree_host(claim.machine, machine):
                yield claim.path
                if claim.recorded_path != claim.path:
                    yield claim.recorded_path

    def encode(self) -> str:
        fields: StaffRecord = {"rows": [row.to_json() for row in self.all_rows], "schema": self.schema,
                                     "pending_retire": list(self.pending_retire), "inputs": list(self.inputs),
                                     "completeness": self.completeness}
        if self.retirement_cleanup:
            fields["retirement_cleanup"] = _retirement_receipts_json(self.retirement_cleanup)
        if self.retired_test_model_keys:
            fields["retired_test_model_keys"] = sorted(self.retired_test_model_keys)
        if self.publication_receipts:
            fields["publication_receipts"] = _publication_receipts_json(self.publication_receipts)
        return json.dumps(fields, sort_keys=True)

    @classmethod
    def decode(cls, text: str) -> StaffSnapshot:
        value = cast(object, json.loads(text))
        if not isinstance(value, dict):
            raise StaffUnreadable("staff snapshot must be an object")
        return _snapshot_value(cast(dict[str, object], value))

    @cached_property
    def backends(self) -> Mapping[StaffId, ClaudeBackend | CodexBackend]:
        return _found_backends(tuple(row for row in self.rows if not row.awaits_legacy_removal), self.running_sessions)

    @cached_property
    def rows_by_id(self) -> dict[StaffId, StaffRow]:
        return {row.id: row for row in self.rows if not row.awaits_legacy_removal}

    def by_id(self, staff_id: StaffId) -> StaffRow | None:
        return self.rows_by_id.get(staff_id) or next((row for row in self.retired_producers if row.id == staff_id), None)

    def parent_of(self, row: StaffRow) -> StaffRow | None:
        return self.by_id(row.parent.id) if isinstance(row.parent, ReportsTo) else None

    def page_name(self, identity: str, unavailable: str = NAME_UNAVAILABLE) -> str:
        """Name a member for a page. A staff id with no row shows `unavailable`, never the id code."""
        member = self.by_id(StaffId(identity))
        if member is not None:
            return member.name
        return unavailable if _valid_id(identity) else identity

    def name_with_runner(self, row: StaffRow) -> str:
        """Name a member for a list. A worker name repeats in many units, so it follows the unit or showrunner that runs it."""
        runner = self.parent_of(row) if base_kind(row.kind) == "worker" else None
        return row.name if runner is None else f"{runner.name}/{row.name}"

    def qualified_name(self, row: StaffRow) -> str:
        names = [row.name]
        while (parent := self.parent_of(row)) is not None:
            names.append(parent.name)
            row = parent
        return "/".join(reversed(names))

    def owner_of(self, reference: str) -> StaffRow | None:
        """Return the member, or the parent unit when the member is a worker."""
        row = self.by_member_reference(reference)
        return self.parent_of(row) if row is not None and base_kind(row.kind) == "worker" else row

    @cached_property
    def rows_by_current_session(self) -> dict[str, StaffRow]:
        """The first row for each session, as a scan in row order finds it."""
        found: dict[str, StaffRow] = {}
        for row in self.rows:
            if not row.awaits_legacy_removal:
                _ = found.setdefault(row.current_session, row)
        return found

    def by_current_session(self, session_id: str) -> StaffRow | None:
        return self.rows_by_current_session.get(session_id)

    def session_member(self, reference: str) -> StaffRow | None:
        """Give an exact conversation priority over a member alias."""
        return self.by_current_session(reference) or self.session_alias(reference)

    def session_alias(self, reference: str) -> StaffRow | None:
        """Return a member only when the address does not select an exact conversation."""
        if not reference or self.by_current_session(reference) is not None:
            return None
        if any(reference in (row.id, row.current_session) for row in self.retired_producers):
            return None
        row = self.rows_by_id.get(StaffId(reference))
        if row is None:
            if len(reference) < 8:
                return None
            candidates = [member for member in self.rows if _current_staff_row(member)
                          and (member.id.startswith(reference) or member.current_session.startswith(reference))]
            if len(candidates) != 1:
                return None
            row = candidates[0]
        if not _current_staff_row(row):
            return None
        if self.running_sessions is None:
            from scripts.message import session_records

            if any(record["sessionId"] == reference for record in session_records.running_sessions()):
                return None
        elif reference in self.running_sessions:
            return None
        return row

    def by_member_reference(self, reference: str) -> StaffRow | None:
        """Resolve a persisted fixed member id or its current conversation."""
        row = self.rows_by_id.get(StaffId(reference)) or self.by_current_session(reference)
        return None if row is not None and row.awaits_legacy_removal else row

    def resolve_member_reference(self, reference: str) -> StaffRow | UnresolvedStaffName:
        """Resolve a staff ID, current session ID, or unique exact name."""
        if not reference:
            return UnresolvedStaffName.UNLISTED
        member = self.by_id(StaffId(reference)) or self.by_current_session(reference)
        if member is not None:
            return member
        matches = [row for row in chain(self.rows, self.retired_producers) if row.name == reference]
        if len(matches) == 1:
            return matches[0]
        return UnresolvedStaffName.AMBIGUOUS if matches else UnresolvedStaffName.UNLISTED

    def by_path(self, names: str) -> StaffRow | None:
        return _row_by_path(self.find(), names)

    def by_worktree(self, machine: str, path: Path) -> StaffRow | None:
        """A producer's worktree is its launch folder and owns no path."""
        resolved = path.expanduser().resolve()
        matches = [(row, folder) for row in self.rows if base_kind(row.kind) != "producer"
                   and isinstance(row.worktree, PresentWorktree) and row.worktree.machine == machine
                   and resolved.is_relative_to(folder := row.worktree.path.resolve())]
        return max(matches, key=lambda match: len(match[1].parts))[0] if matches else None

    def unit_by_worktree(self, machine: str, path: Path) -> StaffRow | None:
        """A path that a live unit holds belongs to that unit; the newest row wins within each state."""
        resolved = path.expanduser().resolve()
        matches = [row for row in reversed(self.rows) if base_kind(row.kind) == "unit"
                   and isinstance(row.worktree, (PresentWorktree, RemovedWorktree))
                   and row.worktree.machine == machine and row.worktree.path.resolve() == resolved]
        return next((row for row in matches if isinstance(row.worktree, PresentWorktree)),
                    next(iter(matches), None))

    def by_doc(self, machine: str, path: Path) -> StaffRow | None:
        document = path.absolute()
        candidates = [row for row in self.rows if not row.awaits_legacy_removal and isinstance(row.doc, (LiveDoc, WrappedDoc))
                      and row.doc.machine == machine]
        exact = next((row for row in candidates if isinstance(row.doc, (LiveDoc, WrappedDoc))
                      and row.doc.path == document), None)
        if exact is not None:
            return exact
        identity = _document_checkout(document)
        if isinstance(identity, OutsideGitCheckout):
            return None
        if isinstance(identity, UnreadableGitCheckout):
            raise StaffRefused(f"{document}: cannot read Git metadata {identity.path}: {identity.reason}")
        matches: list[StaffRow] = []
        for row in candidates:
            if not isinstance(row.doc, (LiveDoc, WrappedDoc)):
                continue
            candidate = _document_checkout(row.doc.path)
            if isinstance(candidate, UnreadableGitCheckout):
                continue
            if candidate == identity:
                try:
                    if declares_merge_checkout(row.doc.path.read_text(encoding="utf-8").splitlines()):
                        continue
                except FileNotFoundError:
                    pass
                except (OSError, UnicodeError) as error:
                    raise StaffRefused(f"{row.doc.path}: cannot read production document: {error}") from error
                matches.append(row)
        if len(matches) > 1:
            names = ", ".join(str(row.id) for row in matches)
            raise StaffRefused(f"{document}: ambiguous production document; staff rows: {names}")
        return next(iter(matches), None)

    def find(self, *, kind: Kind | None = None, parent: StaffId | None = None) -> list[StaffRow]:
        """An omitted kind or parent leaves that field unrestricted."""
        return [row for row in self.rows if not row.awaits_legacy_removal and (kind is None or row.kind == kind)
                and (parent is None or row.parent == ReportsTo(parent))]


    def children(self, parent: StaffId, kind: BaseKind) -> list[StaffRow]:
        """Find child roles in the same family as the parent."""
        owner = self.by_id(parent)
        return self.find(kind=staff_kind(kind, test=owner is not None and is_test_kind(owner.kind)), parent=parent)


def _current_staff_row(row: StaffRow) -> bool:
    return (not row.awaits_legacy_removal and not isinstance(row.worktree, RemovedWorktree)
            and not isinstance(row.doc, WrappedDoc))


def active(record: StaffSnapshot, kind: Kind) -> tuple[StaffRow, ...]:
    """Current members; raw identity and history readers keep using the snapshot."""
    return tuple(row for row in record.rows if row.kind == kind and _current_staff_row(row))


def duty_holder(record: StaffSnapshot, duty: Duty) -> StaffRow | NoDutyHolder:
    """Find the current holder and refuse a record with two holders."""
    holders = [row for row in record.rows if duty in row.duties and _current_staff_row(row)]
    if len(holders) > 1:
        raise StaffRefused(f"{duty}: several current staff rows hold the duty: {', '.join(row.name for row in holders)}")
    return holders[0] if holders else NoDutyHolder()


def require_duty_holder(record: StaffSnapshot, duty: Duty) -> StaffRow:
    """Require a current holder for the duty."""
    holder = duty_holder(record, duty)
    if isinstance(holder, NoDutyHolder):
        raise StaffRefused(f"No staff row holds {duty}.")
    return holder


def showrunner_owner(reference: str, record: StaffSnapshot | None = None) -> StaffRow:
    """Find the showrunner row for a staff ID or production name."""
    record = record if record is not None else snapshot()
    for kind in ("showrunner", "test_showrunner"):
        for row in record.find(kind=kind):
            if reference in (row.id, row.name):
                return row
    raise ValueError(f"{reference}: no showrunner staff row")


@dataclass
class RecordInputs:
    """Attempted source-record reads for one command, including unreadable files."""

    paths: set[str] = field(default_factory=set)

    def __call__(self, path: Path) -> None:
        self.paths.add(str(path.expanduser().absolute()))


@dataclass(frozen=True)
class NewSeedMember:
    """No member matched; ensure the source name under the write lock."""


@dataclass(frozen=True)
class KeepSeedParent:
    """The source did not establish a parent; preserve the current edge."""


@dataclass(frozen=True)
class RootSeedParent:
    """The source establishes a showrunner with no parent."""


@dataclass(frozen=True)
class SeedParent:
    key: str


@dataclass(frozen=True)
class SeedMember:
    key: str
    kind: Kind
    name: str
    match: StaffId | NewSeedMember
    parent: SeedParent | KeepSeedParent | RootSeedParent
    runtime_id: str = ""


def _seed_fields(value: object, keys: set[str]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise StaffRefused("seed input must contain objects")
    fields = cast(dict[str, object], value)
    if set(fields) != keys:
        raise StaffRefused(f"seed object requires {', '.join(sorted(keys))}")
    return fields


def _seed_id(value: object) -> StaffId:
    if not isinstance(value, str) or not _valid_id(value):
        raise StaffRefused("invalid staff id in seed input")
    return StaffId(value)


@dataclass(frozen=True)
class SeedRetirement:
    staff_id: StaffId
    parent: StaffId


@dataclass(frozen=True)
class SeedInput:
    members: tuple[SeedMember, ...]
    retire: tuple[SeedRetirement, ...] = ()

    def to_json(self) -> dict[str, object]:
        members: list[dict[str, object]] = []
        for member in self.members:
            parent = ({"key": member.parent.key} if isinstance(member.parent, SeedParent)
                      else {"mode": "root" if isinstance(member.parent, RootSeedParent) else "keep"})
            members.append({"key": member.key, "kind": member.kind, "name": member.name,
                            "match": None if isinstance(member.match, NewSeedMember) else member.match,
                            "parent": parent, "runtime_id": member.runtime_id})
        return {"members": members, "retire": [{"id": entry.staff_id, "parent": entry.parent}
                                               for entry in self.retire]}

    @classmethod
    def from_json(cls, value: object) -> SeedInput:
        fields = _seed_fields(value, {"members", "retire"})
        raw_members, raw_retire = fields["members"], fields["retire"]
        if not isinstance(raw_members, list) or not isinstance(raw_retire, list):
            raise StaffRefused("seed members and retire must be lists")
        members: list[SeedMember] = []
        for item in cast(list[object], raw_members):
            raw = cast(dict[str, object], item) if isinstance(item, dict) else {}
            keys = {"key", "kind", "name", "match", "parent"}
            entry = _seed_fields(cast(object, item), keys | (set(raw) & {"runtime_id"}))
            runtime = entry.get("runtime_id", "")
            if not isinstance(runtime, str):
                raise StaffRefused("invalid seed native runtime identity")
            key, kind, name, match = (entry[field] for field in ("key", "kind", "name", "match"))
            if not isinstance(key, str) or not key or kind not in _KINDS or not isinstance(name, str):
                raise StaffRefused("invalid seed member")
            parent_value = entry["parent"]
            if not isinstance(parent_value, dict):
                raise StaffRefused("seed parent must be an object")
            parent_fields = cast(dict[str, object], parent_value)
            if "key" in parent_fields:
                parent_key = _seed_fields(parent_fields, {"key"})["key"]
                if not isinstance(parent_key, str) or not parent_key:
                    raise StaffRefused("invalid seed parent key")
                parent: SeedParent | KeepSeedParent | RootSeedParent = SeedParent(parent_key)
            else:
                mode = _seed_fields(parent_fields, {"mode"})["mode"]
                if mode not in ("keep", "root"):
                    raise StaffRefused("invalid seed parent mode")
                parent = RootSeedParent() if mode == "root" else KeepSeedParent()
            members.append(SeedMember(key, kind, name,
                                      NewSeedMember() if match is None else _seed_id(match), parent, runtime))
        retire: list[SeedRetirement] = []
        for item in cast(list[object], raw_retire):
            entry = _seed_fields(item, {"id", "parent"})
            retire.append(SeedRetirement(_seed_id(entry["id"]), _seed_id(entry["parent"])))
        return cls(tuple(members), tuple(retire))


def _default_file() -> Path:
    return staff_record.default_staff_record_path()


def _file_override() -> str:
    return os.environ.get("STAFF_FILE", "")
def record_path() -> Path:
    return _file()


def _refusal_handoff_folder(record: Path, member: StaffId) -> Path:
    return record.with_name(record.name + "-refusal-sessions") / member


def refusal_handoff_paths(member: StaffId) -> list[Path]:
    """Find outgoing sessions that the refusal scan has yet to retain."""
    folder = _refusal_handoff_folder(record_path(), member)
    return sorted(path for path in folder.glob("*") if _valid_id(path.name))


def _retain_refusal_sessions(record: Path, original: StaffSnapshot, proposed: list[StaffRow]) -> None:
    from scripts.lib.atomic_file import write_text_atomic

    for row in proposed:
        previous = original.by_id(row.id)
        if (previous is None or previous.current_session == row.current_session
                or base_kind(previous.kind) not in ("unit", "showrunner", "producer")
                or member_machine(previous) not in ("", OWNER_MACHINE)):
            continue
        marker = _refusal_handoff_folder(record, row.id) / previous.current_session
        if not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(marker, "", new_file_mode=0o600)


def _file() -> Path:
    return Path(_file_override() or _default_file()).expanduser()


def _record_lock_path(record: Path) -> Path:
    return record.with_name(record.name + ".lock")


def _operation_lock_path(record: Path) -> Path:
    return record.with_name("operation.lock")


@dataclass(frozen=True)
class StaffWorktreeWriteAvailable:
    """No held lock prevents the staff worktree write."""


@dataclass(frozen=True)
class StaffWorktreeWriteLockHeld:
    lock: Path


def _probe_worktree_write(*, check_operation: bool) -> StaffWorktreeWriteAvailable | StaffWorktreeWriteLockHeld:
    from scripts.lib import file_lock

    record = _file()
    locks = (_record_lock_path(record),)
    if check_operation:
        locks = (_operation_lock_path(record), *locks)
    for lock in locks:
        try:
            if file_lock.probe_existing_exclusive(lock) is file_lock.LockAvailability.HELD:
                return StaffWorktreeWriteLockHeld(lock.absolute())
        except OSError as error:
            raise StaffUnreadable(f"cannot check staff lock {lock}: {error}") from error
    return StaffWorktreeWriteAvailable()


def worktree_write_lock_status() -> StaffWorktreeWriteAvailable | StaffWorktreeWriteLockHeld:
    """Check the staff locks on the machine that writes the record."""
    if is_owner():
        return _probe_worktree_write(check_operation=False)
    match _remote(["worktree-write-lock-status"]):
        case {"state": "available"}:
            return StaffWorktreeWriteAvailable()
        case {"state": "held", "lock": str() as lock} if Path(lock).is_absolute():
            return StaffWorktreeWriteLockHeld(Path(lock))
        case _:
            raise StaffUnreadable("invalid worktree write lock status from the staff owner")


def is_owner() -> bool:
    """An explicit STAFF_FILE is local state owned by this process."""
    from scripts.agents import remote

    return remote.is_staff_host()


def record_command(script: str, argv: list[str], local: Callable[[list[str]], int], *, returned: str = "") -> int:
    """Run a record command on the staff owner before the local handler takes any locks.

    When natedev gives no answer, the command prints the returned words of the caller too.
    """
    if is_owner():
        return local(argv)
    from scripts.lib import ssh_command
    path = Path(script)
    return ssh_command.forward(f"{path.parent.name}/{path.name}", argv, record=True, returned=returned,
                               label=path.stem, ssh_program=os.environ.get("ZONE_SSH") or "ssh")


def owner_path(path: Path) -> str:
    """Write a path of the home folder so that natedev finds its own copy. The command there expands it."""
    home = Path.home()
    return f"~/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else str(path)


def owner_read(script: str, argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Ask natedev for a fact that the Mac cannot see. Raise ssh_command.OwnerSilent without an answer."""
    from scripts.lib import ssh_command
    path = Path(script)
    return ssh_command.read(f"{path.parent.name}/{path.name}", argv, ssh_program=os.environ.get("ZONE_SSH") or "ssh")


def child_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Remove row lock proofs, staff hints, and operation state from agent environments."""
    from scripts.lib.operation_environment import agent_environment

    return {key: value for key, value in agent_environment(environment).items()
            if not key.startswith("STAFF_ROW_FD_") and key != "STAFF_ID"}


_staff_lock_exports: dict[int, bool] = {}
_staff_lock_exports_guard = Lock()
_darwin_staff_locks = os.uname().sysname == "Darwin"


def operation_fds() -> tuple[int, ...]:
    """Export the operation and row locks for subprocess pass_fds."""
    with _staff_lock_exports_guard:
        paths = [(_operation_lock_path(_file()), "STAFF_OPERATION_FD")]
        paths.extend(_row_lock(variable.removeprefix("STAFF_ROW_FD_"))
                     for variable in os.environ.copy() if variable.startswith("STAFF_ROW_FD_"))
        result: list[int] = []
        for path, variable in paths:
            if (descriptor := _joined_descriptor(path, variable)) is None:
                continue
            if descriptor in _staff_lock_exports:
                _staff_lock_exports[descriptor] = True
            result.append(descriptor)
        return tuple(result)


def _row_lock(key: str) -> tuple[Path, str]:
    return _file().parent / "rows" / f"{key}.lock", "STAFF_ROW_FD_" + key


@contextmanager
def _publish_staff_lock(lock: IO[bytes] | IO[str], variable: str) -> Generator[None]:
    descriptor = lock.fileno()
    previous = os.environ.get(variable)
    with _staff_lock_exports_guard:
        _staff_lock_exports[descriptor] = False
    try:
        os.environ[variable] = str(descriptor)
        yield
    finally:
        if previous is None:
            _ = os.environ.pop(variable, None)
        else:
            os.environ[variable] = previous


def _release_staff_lock(lock: IO[bytes] | IO[str], *, joinable: bool) -> None:
    if joinable:
        with _staff_lock_exports_guard:
            if _staff_lock_exports.pop(lock.fileno(), False):
                return
    try:
        if joinable and _darwin_staff_locks:
            # Clear the join flag before another descriptor can acquire the lock.
            flags = fcntl.fcntl(lock, fcntl.F_GETFL)
            _ = fcntl.fcntl(lock, fcntl.F_SETFL, flags & ~os.O_APPEND)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def _release_staff_lock_on_exit(lock: IO[bytes] | IO[str], *, joinable: bool = False) -> Generator[None]:
    """Install the unlock before a fresh descriptor can acquire the lock."""
    try:
        yield
    except BaseException:
        with suppress(OSError):
            _release_staff_lock(lock, joinable=joinable)
        raise
    else:
        _release_staff_lock(lock, joinable=joinable)


def _current_slot_file(path: Path, descriptor: int) -> bool:
    try:
        return os.path.samestat(path.stat(), os.fstat(descriptor))
    except FileNotFoundError:
        return False


def _prune_slot_file(key: str) -> None:
    path, _variable = _row_lock(key)
    try:
        lock = path.open("rb")
    except FileNotFoundError:
        return
    with lock, _release_staff_lock_on_exit(lock):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if _current_slot_file(path, lock.fileno()):
            path.unlink()


_row_in_operation: ContextVar[StaffRow] = ContextVar("_row_in_operation")


@contextmanager
def row_operation(reference: str) -> Generator[None]:
    """Lock one staff row across lifecycle commands and inherited children."""
    if _joined_operation(*_row_lock(reference)):
        yield
        return
    record = initial_snapshot()
    row = record.by_member_reference(reference)
    if row is None:
        matches = [item for item in record.rows if item.name == reference]
        row = matches[0] if len(matches) == 1 else None
    if row is None:
        yield
        return
    with slot_operation(str(row.id), row.name):
        observation = _row_in_operation.set(row)
        try:
            yield
        finally:
            _row_in_operation.reset(observation)


def _holder_fields() -> dict[str, object]:
    from scripts.lib import lock_holder

    return lock_holder.own_fields()


def _write_slot_holder(lock: IO[bytes]) -> None:
    holder = _holder_fields()
    with suppress(OSError):
        os.ftruncate(lock.fileno(), 0)
        _ = lock.write((json.dumps(holder) + "\n").encode("utf-8"))


def _clear_slot_holder(lock: IO[bytes]) -> None:
    with suppress(OSError):
        os.ftruncate(lock.fileno(), 0)


def _slot_holder(lock: IO[bytes]) -> lock_holder.HolderRecord | None:
    from scripts.lib import lock_holder

    return lock_holder.read_record(lock)


def prove_slot_holder(key: str) -> lock_holder.ProvedLockHolder | None:
    """Prove a holder of the current row lock."""
    from scripts.lib import lock_holder

    path, _ = _row_lock(key)
    with path.open("rb") as lock, _release_staff_lock_on_exit(lock):
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = _slot_holder(lock)
            return lock_holder.prove(path, [holder] if holder is not None else [])
    return None


_UPKEEP_LOCK_WAIT: ContextVar[float | None] = ContextVar("_UPKEEP_LOCK_WAIT", default=None)


@contextmanager
def upkeep_lock_wait(seconds: float) -> Generator[None]:
    token = _UPKEEP_LOCK_WAIT.set(seconds)
    try:
        yield
    finally:
        _UPKEEP_LOCK_WAIT.reset(token)


def _upkeep_pid(holder: lock_holder.HolderRecord) -> int | None:
    with suppress(ValueError):
        arguments = shlex.split(holder.command)
        if "--work" in arguments and any(Path(arg).name == "herdr_upkeep.py" for arg in arguments):
            return holder.pid
    return None


def _acquire_slot(lock: IO[bytes], name: str, *, wait_deadline: float | Literal["no_wait"] = "no_wait",
                  slot_key: str = "") -> None:
    seconds = _UPKEEP_LOCK_WAIT.get()
    deadline = time.monotonic() + seconds if seconds is not None else 0.0
    upkeep_pid: int | None = None
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            holder = _slot_holder(lock)
            if wait_deadline != "no_wait":
                from scripts.agents import worker_lifecycle

                try:
                    worker_lifecycle.acquire_flock(lock, deadline=wait_deadline)
                except worker_lifecycle.OperationDeadlineExpired:
                    holder = _slot_holder(lock) or holder
                else:
                    return
            elif seconds is not None:
                if holder is not None:
                    upkeep_pid = _upkeep_pid(holder)
                if upkeep_pid is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise UpkeepRowBusy(f"Herdr upkeep still holds {name} (pid {upkeep_pid})") from error
                    time.sleep(min(0.05, remaining))
                    continue
            named = holder.description if holder else ""
            raise StaffSlotBusy(f"{name}: another operation holds this row" + (f" ({named})" if named else ""),
                                holder=named, slot_key=slot_key) from error


def wait_for_upkeep_row(row: StaffRow, deadline: float) -> None:
    """Wait for upkeep to release this row before reading liveness."""
    path, _variable = _row_lock(row.id)
    try:
        with (path.open("rb", buffering=0) as lock, _release_staff_lock_on_exit(lock),
              upkeep_lock_wait(max(0, deadline - time.monotonic()))):
            try:
                _acquire_slot(lock, row.name)
            except UpkeepRowBusy:
                raise
            except StaffRefused:
                pass
    except FileNotFoundError:
        pass


@contextmanager
def session_operation(session: str, *, native_key: str) -> Generator[StaffSnapshot]:
    """Lock the native session before its staff row, if it has one."""
    with slot_operation(native_key, session, join=False), ExitStack() as locks:
        record = initial_snapshot()
        row = record.by_current_session(session)
        if row is not None:
            _ = locks.enter_context(slot_operation(row.id, row.name, join=False))
            record = initial_snapshot()
            current = record.by_current_session(session)
            if current is None or current.id != row.id:
                raise StaffRefused(f"{row.name}: the session owner changed while acquiring its row")
        yield record


def slot_operation(key: str, name: str, *, join: bool = True,
                   layout_deadline: float | Literal["no_wait"] = "no_wait") -> AbstractContextManager[None]:
    """Lock a row or a named worker slot across inherited children."""
    return _slot_operation(key, name, join=join, wait_deadline=layout_deadline)


@contextmanager
def _slot_operation(key: str, name: str, *, join: bool = True,
                    wait_deadline: float | Literal["no_wait"] = "no_wait") -> Generator[None]:
    path, variable = _row_lock(key)
    if join and _joined_operation(path, variable):
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        with path.open("a+b", buffering=0) as lock, _release_staff_lock_on_exit(lock, joinable=True):
            _acquire_slot(lock, name, wait_deadline=wait_deadline, slot_key=key)
            # Retirement can unlink the file while an opener waits for the lock.
            if not _current_slot_file(path, lock.fileno()):
                continue
            _write_slot_holder(lock)
            try:
                with _publish_staff_lock(lock, variable):
                    yield
            finally:
                _clear_slot_holder(lock)
            return


@dataclass(frozen=True)
class StaffCopyOwner:
    """A staff row owns the copy."""

    row_id: StaffId


@dataclass(frozen=True)
class RoleCopyOwner:
    """A fixed role owns the copy without a staff row."""

    name: str


CopyOwner = StaffCopyOwner | RoleCopyOwner


def copy_owner(text: str) -> CopyOwner:
    """Read a staff UUID or a fixed role from a copy owner name."""
    try:
        return StaffCopyOwner(StaffId(str(UUID(text))))
    except ValueError:
        return RoleCopyOwner(text)


def _require_copy_owner(selected: StaffCopyOwner, *, warn_if_unreadable: bool) -> None:
    identity = selected.row_id
    try:
        record = authority_snapshot()
    except (OSError, StaffRefused, StaffNotFound, UnicodeError) as error:
        if warn_if_unreadable:
            reason = " ".join(str(error).split())
            print(f"warning: {identity}: cannot read the staff owner for copy publication: {reason}", file=sys.stderr)
        return
    if identity in record.retirement_cleanup:
        raise StaffRefused(f"{identity}: copy cleanup pending. Run agents retire {identity} again.")
    if record.by_id(identity) is None:
        raise StaffRefused(f"{identity}: copy owner is absent from staff")


def precheck_copy_owner(owner: str) -> None:
    """Check for a retirement receipt or an absent owner before copy creation."""
    selected = copy_owner(owner)
    if isinstance(selected, StaffCopyOwner):
        _require_copy_owner(selected, warn_if_unreadable=False)


@contextmanager
def copy_owner_admission(owner: str) -> Generator[None]:
    """Wait briefly for the staff slot before checking ownership and publishing."""
    selected = copy_owner(owner)
    if isinstance(selected, RoleCopyOwner):
        yield
        return

    from scripts.agents import worker_lifecycle

    deadline = worker_lifecycle.effective_deadline(time.monotonic() + _seconds("operation_lock_seconds"))
    with ExitStack() as lock:
        try:
            _ = lock.enter_context(_slot_operation(selected.row_id, selected.row_id, wait_deadline=deadline))
        except StaffSlotBusy:
            pass
        _require_copy_owner(selected, warn_if_unreadable=True)
        yield


@dataclass(frozen=True)
class RowAvailable:
    """No operation holds the staff row."""


@dataclass(frozen=True)
class RowBusy:
    """An operation holds the row without a proved move target."""


@dataclass(frozen=True)
class RowMoving:
    target: str


def _move_fields(descriptor: int) -> dict[str, object]:
    try:
        value = cast(object, json.loads(os.pread(descriptor, 1024, 0)))
    except (ValueError, UnicodeError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def row_activity(key: str) -> RowAvailable | RowBusy | RowMoving:
    """Read the row lock without creating it or joining its owner."""
    from scripts.lib import process_start

    path, _ = _row_lock(key)
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return RowAvailable()
    with stream, _release_staff_lock_on_exit(stream):
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            fields = _move_fields(stream.fileno())
            pid, start, target = fields.get("pid"), fields.get("start"), fields.get("target")
            if isinstance(pid, int) and isinstance(start, str) and isinstance(target, str):
                owner = process_start.process_start(pid)
                if isinstance(owner, process_start.Started) and owner.start == start:
                    return RowMoving(target)
            return RowBusy()
        return RowAvailable()


@contextmanager
def mark_row_move(key: str, target: str) -> Generator[None]:
    """Publish the move while the caller holds the row lock."""
    path, variable = _row_lock(key)
    if not _joined_operation(path, variable):
        raise StaffRefused("the move does not hold the row")
    with path.open("r+b") as stream:
        def write(fields: dict[str, object]) -> None:
            _ = stream.seek(0)
            _ = stream.write(json.dumps(fields).encode())
            _ = stream.truncate()
            stream.flush()

        holder = _holder_fields()
        write(holder | {"target": target} if holder.get("start") else holder)
        try:
            yield
        finally:
            write(holder)


def _descriptor_holds_staff_lock(descriptor: int) -> bool:
    if _darwin_staff_locks:
        import struct

        # F_GETLK reports the current lock. Check the descriptor flags last.
        layout = struct.Struct("=qqihh")
        query = layout.pack(0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
        reply = fcntl.fcntl(descriptor, fcntl.F_GETLK, query)
        if layout.unpack(reply) != (0, 0, -1, fcntl.F_WRLCK, os.SEEK_SET):
            return False
        flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
        join_flags = os.O_APPEND | 0x4000  # Darwin FWASLOCKED
        return flags & join_flags == join_flags
    info = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
    return any(line.startswith("lock:") and line.split()[2:5] == ["FLOCK", "ADVISORY", "WRITE"]
               for line in info.splitlines())


def _joined_descriptor(path: Path, variable: str) -> int | None:
    """Read the inherited lock proof without acquiring a lock."""
    try:
        descriptor = int(os.environ[variable])
        if _current_slot_file(path, descriptor) and _descriptor_holds_staff_lock(descriptor):
            return descriptor
    except (KeyError, ValueError, OverflowError, OSError):
        pass
    return None


def _joined_operation(path: Path, variable: str = "STAFF_OPERATION_FD") -> bool:
    return _joined_descriptor(path, variable) is not None


def _operation_lock_holder(path: Path) -> str:
    """Read the kernel's current flock owner; inherited locks can outlive that pid.

    One table read can omit a held lock while other locks change, so the shared reader reads it again (L2887).
    """
    from scripts.lib import file_lock

    pid = file_lock.lock_holder(str(path))
    return f"pid {pid}" if pid else "holder pid unavailable"


def _wait_for_operation_lock(descriptor: int, path: Path) -> None:
    from scripts.agents import worker_lifecycle

    limit = _wait_seconds("operation_lock_seconds")
    started = time.monotonic()
    try:
        worker_lifecycle.acquire_flock(descriptor, deadline=started + limit)
    except worker_lifecycle.OperationDeadlineExpired as error:
        raise worker_lifecycle.OperationDeadlineExpired(
            f"staff operation lock {path}: refused after {time.monotonic() - started:.2f}s; "
            + f"{_operation_lock_holder(path)}; limit {limit:.2f}s") from error


def operation() -> AbstractContextManager[None]:
    """Order source changes, joining only a proven inherited operation lock."""
    from scripts.agents import worker_lifecycle

    @contextmanager
    def locked() -> Generator[None]:
        path = _operation_lock_path(_file())
        if _joined_operation(path):
            yield
            return
        with ExitStack() as resources:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                lock = resources.enter_context(path.open("a", encoding="utf-8"))
                _ = resources.enter_context(_release_staff_lock_on_exit(lock, joinable=True))
                _wait_for_operation_lock(lock.fileno(), path)
            except worker_lifecycle.OperationDeadlineExpired:
                raise
            except OSError as error:
                raise StaffUnreadable(f"staff operation: {error}") from error
            with _publish_staff_lock(lock, "STAFF_OPERATION_FD"):
                yield

    return locked()


def _parent_kinds(kind: Kind) -> tuple[Kind, ...]:
    match kind:
        case "producer" | "test_producer" | "session":
            return ()
        case "worker":
            return ("unit", "showrunner")
        case "test_worker":
            return ("test_unit", "test_showrunner")
        case "test_unit" | "test_showrunner":
            return ("test_showrunner",)
        case "unit" | "showrunner":
            return ("showrunner",)


def validate_name(kind: Kind, name: str) -> None:
    """Check a staff name before a caller writes its operation journal."""
    if not name or _valid_id(name) or name != name.strip() or "/" in name or any(
        ord(character) < 32 or ord(character) == 127 for character in name
    ):
        raise StaffRefused(f"invalid short staff name: {name!r}")
    if base_kind(kind) == "worker":
        _ = WorkerName.parse(name)
    if kind == "session":
        from scripts.message.address import reserved_recipient

        if reserved_recipient(name):
            raise StaffRefused(f"{name}: reserved message address")


def validate_unit_name_for_write(name: str) -> None:
    """Reserve the -unit suffix for references to existing units."""
    if name.endswith("-unit"):
        raise StaffRefused(f"unit name {name!r} must not end in -unit")


def require_available_name(name: str, other_rows: Iterable[StaffRow]) -> None:
    """Refuse a name that another row held before."""
    folded = name.casefold()
    if any(held.casefold() == folded for row in other_rows for held in row.former_names):
        raise StaffRefused(f"{name}: another staff row has this name")


def require_test_name(name: str, rows: Iterable[StaffRow]) -> None:
    _require_available_current_name(name, (row for row in rows if not is_test_kind(row.kind)))


def _require_available_current_name(name: str, other_rows: Iterable[StaffRow]) -> None:
    folded = name.casefold()
    if any(row.name.casefold() == folded for row in other_rows):
        raise StaffRefused(f"{name}: another staff row has this name")


def _validate(rows: list[StaffRow], unknown_rows: Sequence[dict[str, object]] = ()) -> None:
    """Check the complete proposed graph before any bytes are replaced."""
    if any(row.duties for row in rows):
        record = StaffSnapshot(tuple(rows))
        for duty in Duty:
            _ = duty_holder(record, duty)
    indexed: dict[StaffId, StaffRow] = {}
    unknown = {cast(str, row["id"]) for row in unknown_rows}
    sessions = {cast(str, row.get("current_session", row["id"])) for row in unknown_rows}
    names: set[tuple[Kind, ReportsTo | StaffRoot | None, str]] = set()
    folded_names: set[str] = set()
    standalone_names: set[str] = set()
    worktrees: set[tuple[str, Path]] = set()
    for row in rows:
        if row.id in indexed or row.id in unknown:
            raise StaffRefused(f"duplicate staff id: {row.id}")
        indexed[row.id] = row
        if not _valid_id(row.current_session):
            raise StaffRefused(f"{row.id}: invalid current session")
        if row.current_session in sessions:
            raise StaffRefused(f"duplicate current session: {row.current_session}")
        sessions.add(row.current_session)
        role = base_kind(row.kind)
        if (role == "session") != isinstance(row.launch_folder, SessionLaunchFolder):
            raise StaffRefused(f"{row.name}: only a session has a standalone launch folder")
        if role not in ("unit", "producer") and not isinstance(row.worktree, WorktreeUnfilled):
            raise StaffRefused(f"{row.kind} cannot hold worktree")
        if role not in ("showrunner", "producer") and not isinstance(row.doc, DocUnfilled):
            raise StaffRefused(f"{row.kind} cannot hold doc")
        if isinstance(row.clone_of, ProducerClone) and (role != "producer" or not isinstance(row.doc, DocUnfilled)):
            raise StaffRefused(f"{row.name}: a producer clone cannot own a document")
        if role != "producer" and isinstance(row.worktree, PresentWorktree):
            # Two producers can start in one folder; a producer's worktree owns no path.
            location = (row.worktree.machine, row.worktree.path)
            if location in worktrees:
                raise StaffRefused(f"duplicate present worktree: {location[0]}:{location[1]}")
            worktrees.add(location)
        if row.kind not in _KINDS:
            raise StaffRefused(f"invalid staff kind: {row.kind}")
        validate_name(row.kind, row.name)
        folded = row.name.casefold()
        if folded in standalone_names or (row.kind == "session" and folded in folded_names):
            raise StaffRefused(f"{row.name}: another staff row has this name")
        if row.kind == "session":
            standalone_names.add(folded)
        folded_names.add(folded)
        for former_name in row.former_names:
            validate_name("unit", former_name)
        key = (row.kind, None if role == "showrunner" else row.parent, row.name)
        if key in names:
            raise StaffRefused(f"{row.kind} name already exists: {row.name}")
        names.add(key)
    for row in rows:
        if isinstance(row.parent, StaffRoot):
            if base_kind(row.kind) not in ("showrunner", "producer", "session"):
                raise StaffRefused(f"{row.kind} {row.name} requires a parent")
        elif row.kind == "session":
            raise StaffRefused(f"{row.name}: a session cannot have a parent")
        elif row.parent.id not in unknown:
            parent = indexed.get(row.parent.id)
            allowed = _parent_kinds(row.kind)
            if row.kind == "worker" and isinstance(row.job_binding, DocumentJobBinding):
                allowed = (*allowed, "producer")
            if row.kind == "test_worker" and isinstance(row.job_binding, DocumentJobBinding):
                allowed = (*allowed, "test_producer")
            if parent is None or parent.kind not in allowed:
                raise StaffRefused(f"{row.kind} {row.name} requires a {' or '.join(allowed)} parent: {row.parent.id}")
    # Once a chain is checked, every later chain reaching it is already known to end.
    checked: set[StaffId] = set()
    for row in rows:
        chain: set[StaffId] = set()
        current = row
        while current.id not in checked:
            if current.id in chain:
                raise StaffRefused(f"staff parent loop at {current.name}")
            chain.add(current.id)
            if isinstance(current.parent, StaffRoot) or current.parent.id in unknown:
                break
            current = indexed[current.parent.id]
        checked.update(chain)


def _decode(text: str) -> object:
    try:
        return cast(object, json.loads(text))
    except (ValueError, RecursionError) as error:
        raise StaffUnreadable(f"invalid staff JSON: {error}") from error


def _rows(value: object) -> list[StaffRow]:
    if not isinstance(value, list):
        raise StaffUnreadable("staff rows must be a list")
    rows: list[StaffRow] = []
    unknown: list[dict[str, object]] = []
    for item in cast(list[object], value):
        fields = cast(dict[str, object], item) if isinstance(item, dict) else dict[str, object]()
        if isinstance(fields.get("kind"), str) and fields["kind"] not in _KINDS:
            unknown.append(fields)
            # _clean_parse finds this print from the data; a new parse print must update it too.
            print(f"staff anomaly: row {fields.get('id')}: unknown kind {fields['kind']}; skipped", file=sys.stderr)
            continue
        rows.append(StaffRow.from_json(cast(object, item)))
    try:
        _validate(rows, unknown)
    except StaffRefused as error:
        raise StaffUnreadable(str(error)) from error
    rows.sort(key=lambda row: row.id)
    return rows


def _local_text() -> str:
    path = _file()
    try:
        return staff_record.read_staff_text(path)
    except FileNotFoundError as error:
        raise StaffAbsent(f"cannot read staff record: {error}") from error
    except (OSError, UnicodeError) as error:
        raise StaffUnreadable(f"cannot read staff record {path}: {error}") from error


def _record_fields(text: str) -> dict[str, object]:
    try:
        value = _decode(text)
    except StaffUnreadable as error:
        raise StaffUnreadable(f"cannot read staff record {_file()}: {error}") from error
    if not isinstance(value, dict):
        raise StaffUnreadable("staff record must be an object")
    fields = cast(dict[str, object], value)
    schema = fields.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        raise StaffUnreadable(f"unsupported staff schema: {schema!r}")
    return fields


def _local_fields() -> dict[str, object]:
    """Read the local record without constructing every staff row."""
    return _record_fields(_local_text())


# A process reads the same staff text many times; the last clean parse serves each read of that text.
_PARSED: dict[str, tuple[str, StaffSnapshot]] = {}


def _clean_parse(fields: dict[str, object], loaded: StaffSnapshot) -> bool:
    """True when the parse printed no anomaly, so a later read of the same text prints none either."""
    rows = fields.get("rows")
    return (isinstance(rows, list) and len(cast(list[object], rows)) == len(loaded.all_rows)
            and not any("role" in row.unknown_fields or "home" in row.unknown_fields for row in loaded.all_rows))


def _load(*, initial: bool = False) -> StaffSnapshot:
    try:
        text = _local_text()
    except StaffAbsent:
        if initial:
            return StaffSnapshot(())
        raise
    path = str(_file().absolute())
    parsed = _PARSED.get(path)
    if parsed is not None and parsed[0] == text:
        # A new snapshot finds backends again; they follow session files, not the staff text.
        return replace(parsed[1])
    fields = _record_fields(text)
    loaded = replace(_snapshot_value(fields), inputs=(path,))
    _PARSED.clear()
    if _clean_parse(fields, loaded):
        _PARSED[path] = (text, loaded)
    return loaded


def local_by_current_session(session_id: str) -> StaffRow | None:
    """Read one local row for a hook without constructing the other rows."""
    rows = _local_fields().get("rows")
    if not isinstance(rows, list):
        raise StaffUnreadable("staff rows must be a list")
    for value in cast(list[object], rows):
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            if fields.get("current_session", fields.get("id")) == session_id:
                row = StaffRow.from_json(fields)
                return None if row.awaits_legacy_removal else row
    return None


def local_guard_member(session_id: str) -> StaffRow | GuardMembership:
    """Find the showrunner to check, or prove the session has no enrollment."""
    if not is_owner():
        return GuardMembership.NEEDS_AUTHORITY
    member = staff_record.guard_member(_local_fields(), session_id)
    return StaffRow.from_json(member.fields) if isinstance(member, staff_record.MatchingShowrunner) else member


def backend(row: StaffRow) -> ClaudeBackend | CodexBackend | BackendUnavailable:
    """Find the backend for this row's current session."""
    return (BACKEND_UNAVAILABLE if row.awaits_legacy_removal
            else _found_backends((row,)).get(row.id, BACKEND_UNAVAILABLE))


def _found_backends(rows: Sequence[StaffRow],
                    running: frozenset[str] | None = None) -> dict[StaffId, ClaudeBackend | CodexBackend]:
    """Find worker sessions with one scan of each real session folder."""
    from scripts.lib.transcripts import transcript_stems
    from scripts.message import session_records as sessions

    wanted: dict[StaffId, StaffId] = {}
    found: dict[StaffId, ClaudeBackend | CodexBackend] = {}
    for row in rows:
        if base_kind(row.kind) != "worker":
            continue
        owner = _resolve_owner(row, row.id)
        if isinstance(owner, LegacyOwner):
            wanted[row.current_session] = row.id
        elif isinstance(owner, StaffOwner):
            if owner.family == "claude":
                found[row.id] = ClaudeBackend()
            elif isinstance(row.home, SessionHome):
                found[row.id] = CodexBackend(row.home.path)
    if not wanted:
        return found
    accounts = import_module("scripts.whoami.agent_accounts")
    observe_home = cast(Callable[[], object], accounts.observe_workers_home)
    find_homes = cast(Callable[[object], list[Path]], accounts.codex_homes)
    homes = find_homes(observe_home())
    if os.environ.get("CODEX_HOME"):
        homes.insert(0, Path(os.environ["CODEX_HOME"]))
    recorded_homes = {row.id: row.home.path for row in rows if isinstance(row.home, SessionHome)}
    codex_sessions: set[StaffId] = set()
    threads = frozenset(str(key) for key in wanted)
    ids_by_folder: dict[Path, list[StaffId]] = {}
    for home in dict.fromkeys(homes):
        try:
            for folder in ("sessions", "archived_sessions"):
                real_folder = (home / folder).resolve()
                if real_folder not in ids_by_folder:
                    ids_by_folder[real_folder] = [StaffId(stem[-36:]) for stem in transcript_stems(real_folder, threads)]
                for session_id in ids_by_folder[real_folder]:
                    identity = wanted.get(session_id)
                    if identity is not None:
                        codex_sessions.add(identity)
                        if recorded_homes.get(identity) == home:
                            found[identity] = CodexBackend(home)
        except OSError as error:
            print(f"anomaly: {home}: {error}", file=sys.stderr)
    if running is None:
        running = (frozenset(record["sessionId"] for record in sessions.running_sessions())
                   if any(identity not in codex_sessions for identity in wanted.values()) else frozenset())
    claude_candidates = {current: identity for current, identity in wanted.items() if identity not in codex_sessions}
    transcripts = sessions.transcript_session_ids(claude_candidates.keys() - running)
    for current, identity in claude_candidates.items():
        if current in running or current in transcripts:
            found[identity] = ClaudeBackend()
    return found


def _snapshot_value(fields: dict[str, object]) -> StaffSnapshot:
    pending = fields.get("pending_retire", [])
    if not isinstance(pending, list) or any(not isinstance(item, str) or not _valid_id(item)
                                             for item in cast(list[object], pending)):
        raise StaffUnreadable("invalid pending retirement ids")
    inputs = fields.get("inputs", [])
    if not isinstance(inputs, list) or any(not isinstance(path, str) or not Path(path).is_absolute()
                                         for path in cast(list[object], inputs)):
        raise StaffUnreadable("invalid staff input paths")
    raw_rows = fields.get("rows")
    rows = _rows(raw_rows)
    completeness = (StaffCompleteness.COMPLETE
                    if len(cast(list[object], raw_rows)) == len(rows)
                    and fields.get("completeness", StaffCompleteness.COMPLETE) == StaffCompleteness.COMPLETE
                    else StaffCompleteness.INCOMPLETE)
    raw_cleanup = fields.get("retirement_cleanup", {})
    if not isinstance(raw_cleanup, dict):
        raise StaffUnreadable("invalid retirement cleanup receipts")
    cleanup: dict[StaffId, RetirementCleanupReceipt] = {}
    for identity, receipt in cast(dict[str, object], raw_cleanup).items():
        if not _valid_id(identity):
            raise StaffUnreadable("invalid retirement cleanup receipt")
        decoded = _retirement_receipt(receipt)
        if isinstance(decoded, RetiredUnitCopyCleanup) and StaffId(identity) not in decoded.members:
            raise StaffUnreadable("invalid retired unit copy cleanup owner")
        cleanup[StaffId(identity)] = decoded
    model_keys = fields.get("retired_test_model_keys", [])
    if not isinstance(model_keys, list) or any(not isinstance(key, str) for key in cast(list[object], model_keys)):
        raise StaffUnreadable("invalid retired test model keys")
    proofs = fields.get("priority_request_proofs", {})
    if not isinstance(proofs, dict):
        raise StaffUnreadable("invalid priority request proofs")
    try:
        priority_request_proofs = {PriorityRequestKey.read(key): PriorityRequestOutcome(outcome)
                                   for key, outcome in cast(dict[object, str], proofs).items()}
    except (StaffRefused, ValueError) as error:
        raise StaffUnreadable("invalid priority request proofs") from error
    return StaffSnapshot(tuple(rows),
                         tuple(sorted({StaffId(item) for item in cast(list[str], pending)})),
                         tuple(cast(list[str], inputs)), cast(int, fields.get("schema", 2)),
                         all("current_session" in item for item in cast(list[dict[str, object]], fields.get("rows", []))),
                         priority_request_proofs=priority_request_proofs,
                         retirement_cleanup=cleanup,
                         retired_test_model_keys=frozenset(cast(list[str], model_keys)),
                         completeness=completeness,
                         publication_receipts=_decode_publication_receipts(fields.get("publication_receipts", {})))


def _decode_publication_receipts(value: object) -> dict[UUID, StaffPublicationReceipt]:
    if not isinstance(value, dict):
        raise StaffUnreadable("invalid staff publication receipts")
    result: dict[UUID, StaffPublicationReceipt] = {}
    for key, item in cast(dict[str, object], value).items():
        match item:
            case [str() as purpose, str() as outcome]:
                try:
                    result[UUID(key)] = StaffPublicationReceipt(purpose, PublicationOutcome(outcome))
                except ValueError as error:
                    raise StaffUnreadable("invalid staff publication receipt") from error
            case _:
                raise StaffUnreadable("invalid staff publication receipt")
    return result


def _publication_receipts_json(receipts: Mapping[UUID, StaffPublicationReceipt]) -> dict[str, list[str]]:
    return {str(operation): [receipt.purpose, receipt.outcome] for operation, receipt in receipts.items()}


def _retirement_receipt(value: object) -> RetirementCleanupReceipt:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
        return value
    if not isinstance(value, dict):
        raise StaffUnreadable("invalid retirement cleanup receipt")
    fields = cast(dict[str, object], value)
    match fields:
        case {"token": str(token), "copy_machine": str(machine), "members": members,
              "sessions": sessions, "parent": str(parent)} if isinstance(members, list) and isinstance(sessions, list):
            removed = cast(list[object], members)
            native = cast(list[object], sessions)
            if (re.fullmatch(r"[0-9a-f]{32}", token) and machine and machine == worktree_host(machine)
                    and _valid_id(parent) and removed and len(native) == len(removed)
                    and all(isinstance(item, str) and _valid_id(item) for item in (*removed, *native))):
                member_ids = tuple(StaffId(item) for item in cast(list[str], removed))
                session_ids = tuple(StaffId(item) for item in cast(list[str], native))
                if len(set(member_ids)) == len(member_ids) and len(set(session_ids)) == len(session_ids):
                    return RetiredUnitCopyCleanup(token, machine, member_ids, session_ids, StaffId(parent))
        case {"token": str(token), "machine": str(machine), "path": str(path), "recorded_path": str(recorded)}:
            if (re.fullmatch(r"[0-9a-f]{32}", token) and machine and machine == machine.strip()
                    and Path(path).is_absolute() and Path(recorded).is_absolute()):
                return RetirementCheckoutClaim(token, machine, Path(path), Path(recorded))
        case {"token": str(token), "showrunner_machine": str(machine)}:
            names = fields.get("test_names", [])
            if (re.fullmatch(r"[0-9a-f]{32}", token) and machine and machine == machine.strip()
                    and isinstance(names, list) and all(isinstance(name, str) and name for name in cast(list[object], names))):
                return ShowrunnerRetirementReceipt(token, machine, tuple(cast(list[str], names)))
        case _:
            pass
    raise StaffUnreadable("invalid retirement cleanup receipt")


def _retirement_receipts_json(receipts: Mapping[StaffId, RetirementCleanupReceipt]) -> dict[StaffId, object]:
    return {identity: receipt if isinstance(receipt, str) else receipt.to_json()
            for identity, receipt in receipts.items()}


def _remote(arguments: list[str], *, input_text: str | None = None, machine: str = OWNER_MACHINE) -> object:
    # Direct worker writers run inside the caller's membership lock. Match the
    # local API's row transaction without entering the outer lifecycle operation.
    import shlex
    import subprocess
    from scripts.agents import worker_lifecycle
    from scripts.lib import peer_reach, ssh_text

    if arguments[:2] == ["ensure", "worker"] or arguments[0] in ("update-current-session", "ensure-worker"):
        arguments = [*arguments, "--row-write"]
    elif arguments[0] == "retire":
        arguments = [*arguments, "--worker-row"]
    timeout = _wait_seconds("remote_seconds")
    removes_retired_unit = arguments[0] == "remove-retired-unit"
    work = "~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py " + shlex.join([*arguments, "--json"])
    try:
        done = peer_reach.confirmed_process(
            machine, ("ssh", "-o", "BatchMode=yes", machine), work,
            lambda argv: subprocess.run(argv, stdin=subprocess.DEVNULL if input_text is None else None,
                                        input=input_text, capture_output=True, text=True, timeout=timeout, check=False))
    except UnicodeError as error:
        if removes_retired_unit:
            raise RetiredUnitRemovalUnconfirmed() from error
        raise
    except (OSError, subprocess.TimeoutExpired) as error:
        if removes_retired_unit:
            raise RetiredUnitRemovalUnconfirmed() from error
        if time.monotonic() >= worker_lifecycle.effective_deadline():
            raise worker_lifecycle.OperationDeadlineExpired("staff remote deadline expired") from error
        raise StaffUnreachable(machine) from error
    if done.returncode and removes_retired_unit:
        raise RetiredUnitRemovalUnconfirmed()
    reason = done.stderr.strip()
    if done.returncode == 1 and reason.startswith("staff member not found: "):
        raise StaffNotFound(StaffId(reason.removeprefix("staff member not found: ")))
    if done.returncode == 2:
        if reason.startswith("StaffSlotBusy: "):
            raise StaffSlotBusy(reason.removeprefix("StaffSlotBusy: "))
        if reason.startswith("StaffRefused: "):
            raise StaffRefused(reason.removeprefix("StaffRefused: "))
        if reason.startswith("StaffAbsent: "):
            raise StaffAbsent(reason.removeprefix("StaffAbsent: "))
        if reason.startswith("StaffUnreachable: ") and reason.endswith(" not reached"):
            raise StaffUnreachable(reason.removeprefix("StaffUnreachable: ").removesuffix(" not reached"))
        if reason.startswith("StaffUnreadable: "):
            raise StaffUnreadable(reason.removeprefix("StaffUnreadable: "))
        if reason.startswith("OperationDeadlineExpired: "):
            raise StaffUnreadable(reason)
    if done.returncode != 0:
        if done.returncode == 255 or not reason:
            raise StaffUnreachable(machine)
        raise StaffUnreadable(reason)
    if done.stderr:
        print(done.stderr, end="", file=sys.stderr)
    reply = done.stdout
    if "--gzip" in arguments:
        try:
            reply = ssh_text.unpack(reply)
        except ValueError as error:
            raise StaffUnreadable(f"{machine}: {error}") from error
    try:
        return _decode(reply)
    except StaffUnreadable as error:
        if removes_retired_unit:
            raise RetiredUnitRemovalUnconfirmed() from error
        raise


def _remote_row(arguments: list[str]) -> StaffRow:
    return StaffRow.from_json(_remote(arguments))


@dataclass(frozen=True)
class RecordedProducerCreation:
    name: str
    marker: str

    def to_json(self) -> dict[str, str]:
        return {"name": self.name, "marker": self.marker}


class ProducerCreationRegistryStatus(Enum):
    ABSENT = "no creation marker"
    UPDATED = "registry update complete"


def _read_remote_producer_creation(name: str) -> RecordedProducerCreation | ProducerCreationRegistryStatus:
    try:
        result = _remote(["producer-creation", "read-named", f"--name={name}"])
    except StaffUnreadable as error:
        last_line = str(error).rpartition("\n")[2]
        if ": error: argument creation_action: invalid choice: 'read-named' (choose from " not in last_line:
            raise
        result = _remote(["producer-creation", "read", f"--name={name}"])
        if isinstance(result, str):
            return RecordedProducerCreation(name, result) if result else ProducerCreationRegistryStatus.ABSENT
        raise StaffUnreadable("invalid producer creation response") from error
    if result == "":
        return ProducerCreationRegistryStatus.ABSENT
    if isinstance(result, dict):
        fields = cast(dict[str, object], result)
        saved_name = fields.get("name")
        saved_marker = fields.get("marker")
        if (isinstance(saved_name, str) and saved_name.casefold() == name.casefold()
                and isinstance(saved_marker, str) and saved_marker):
            return RecordedProducerCreation(saved_name, saved_marker)
    raise StaffUnreadable("invalid producer creation response")


def producer_creation_registry(action: str, name: str,
                               marker: str = "") -> RecordedProducerCreation | ProducerCreationRegistryStatus:
    """Use the staff owner for shared producer creation marker operations."""
    if not is_owner():
        if action == "read":
            return _read_remote_producer_creation(name)
        result = _remote(["producer-creation", action, f"--name={name}", f"--marker={marker}"])
        if result != "":
            raise StaffUnreadable("invalid producer creation response")
        return ProducerCreationRegistryStatus.UPDATED
    edit = cast(Callable[[str, str, str], RecordedProducerCreation | ProducerCreationRegistryStatus],
                import_module("scripts.agents.producer_creation").owner_registry_action)
    try:
        return edit(action, name, marker)
    except ValueError as error:
        raise StaffRefused(str(error)) from error
    except OSError as error:
        raise StaffUnreadable(str(error)) from error


def _all_rows() -> list[StaffRow]:
    return list(_load().rows) if is_owner() else _rows(_remote(["show"]))


@dataclass(frozen=True)
class ReadStaffAuthority:
    """Read staff from its authority for this command."""


_command_snapshot: ContextVar[StaffSnapshot | ReadStaffAuthority] = ContextVar(
    "staff_snapshot", default=ReadStaffAuthority())


@contextmanager
def supplied_snapshot(record: StaffSnapshot) -> Generator[None]:
    """Use the caller's staff snapshot for this command only."""
    token = _command_snapshot.set(record)
    try:
        yield
    finally:
        _command_snapshot.reset(token)


def snapshot() -> StaffSnapshot:
    supplied = _command_snapshot.get()
    if isinstance(supplied, StaffSnapshot):
        return supplied
    return authority_snapshot()


def authority_snapshot() -> StaffSnapshot:
    """Read the current staff record from its authority."""
    if is_owner():
        return replace(_load(), production=not _file_override())
    return _authority_snapshot_over_ssh()


def mirror_authority_snapshot() -> StaffSnapshot:
    """Read the staff authority from a workstation or a remote mirror host."""
    from scripts.agents import remote

    if _file_override() or worktree_host(remote.local_machine()) == OWNER_MACHINE:
        return replace(_load(), production=not _file_override())
    return _authority_snapshot_over_ssh()


def _authority_snapshot_over_ssh() -> StaffSnapshot:
    value = _remote(["show", "--snapshot", "--gzip"])
    if not isinstance(value, dict):
        raise StaffUnreadable("staff snapshot must be an object")
    fields = cast(dict[str, object], value)
    return replace(_snapshot_value({"completeness": StaffCompleteness.INCOMPLETE, **fields}), production=True)


def provides_peer_authority() -> bool:
    """Return whether this process owns the production staff record."""
    return not _file_override() and is_owner()


def decode_authority_snapshot(text: str) -> StaffSnapshot:
    """Read a peer snapshot and reject records with parse anomalies."""
    fields = _record_fields(text)
    record = _snapshot_value(fields)
    if not _clean_parse(fields, record):
        raise StaffUnreadable("peer staff snapshot contains unreadable rows")
    return replace(record, production=True)


def local_snapshot() -> StaffSnapshot:
    """Read only this machine's retained record; never contact its remote owner."""
    return _load()


def local_recipient(target: str) -> StaffRow | UnresolvedStaffName:
    """Find the row for a staff address, staff ID, path or unique name in this machine's record.

    A `session:`, `codex:`, `uds:` or `worker:` address names another mailbox and no row.
    """
    record = local_snapshot()
    kind, separator, identity = target.partition(":")
    if separator:
        row = record.by_id(StaffId(identity)) if kind == "staff" else None
        return row if row is not None else UnresolvedStaffName.UNLISTED
    return record.by_path(target) or record.resolve_member_reference(target)


def wait_for_writes() -> None:
    """Read the local record after pending staff transactions finish."""
    from scripts.agents import worker_lifecycle

    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _record_lock_path(path).open("a", encoding="utf-8") as lock, _release_staff_lock_on_exit(lock):
        worker_lifecycle.acquire_flock(lock, mode=fcntl.LOCK_SH)


def initial_snapshot() -> StaffSnapshot:
    """Read a writer's starting record, including an installation not yet seeded."""
    supplied = _command_snapshot.get()
    if isinstance(supplied, StaffSnapshot):
        return supplied
    try:
        return replace(snapshot(), production=False)
    except StaffAbsent:
        return StaffSnapshot(())


def _row_by_id(rows: Sequence[StaffRow], staff_id: StaffId) -> StaffRow | None:
    return next((row for row in rows if row.id == staff_id), None)


def _row_by_path(rows: Sequence[StaffRow], names: str) -> StaffRow | None:
    parts = names.split("/")
    if not all(parts) or len(parts) > len(_KINDS):
        return None
    # A root kind starts its own path.
    roots = [row for row in rows if base_kind(row.kind) in ("showrunner", "producer", "session") and row.name == parts[0]]
    row = roots[0] if len(roots) == 1 else None
    for name in parts[1:]:
        if row is None:
            return None
        parent = row.id
        matches = [member for member in rows
                   if base_kind(member.kind) != "showrunner" and member.parent == ReportsTo(parent) and member.name == name]
        row = matches[0] if len(matches) == 1 else None
    return row


def _lookup(rows: Sequence[StaffRow], target: str) -> StaffRow | None:
    from scripts.agents import remote

    record = StaffSnapshot(tuple(rows))
    row = record.by_member_reference(target) or record.by_path(target)
    if row is None and Path(target).is_absolute():
        return record.by_worktree(remote.local_machine(), Path(target))
    return row


def by_id(staff_id: StaffId) -> StaffRow | None:
    return snapshot().by_id(staff_id)


def by_current_session(session_id: str) -> StaffRow | None:
    return snapshot().by_current_session(session_id)


def current_session_target(target: str) -> str:
    """Resolve a retained member address when delivering to its live conversation."""
    if not target.startswith("session:"):
        return target
    membership = initial_snapshot()
    row = membership.rows_by_id.get(StaffId(target[8:])) or membership.session_alias(target[8:])
    return "session:" + row.current_session if row is not None else target


def by_path(names: str) -> StaffRow | None:
    return snapshot().by_path(names)


def find(*, kind: Kind | None = None, parent: StaffId | None = None) -> list[StaffRow]:
    """Find members; an omitted kind or parent leaves that field unrestricted."""
    return snapshot().find(kind=kind, parent=parent)


def serving_merge_unit(production_staff_id: str, record: StaffSnapshot | None = None) -> StaffRow | None:
    """Find the merge unit of the production or its nearest ancestor, in the given record or the current one."""
    record = record or snapshot()
    production = record.by_id(StaffId(production_staff_id))
    while production is not None and base_kind(production.kind) == "showrunner":
        unit = next((row for row in record.children(production.id, "unit")
                     if _current_staff_row(row) and row.unit_type == UnitDetails("merge")), None)
        if unit is not None:
            return unit
        production = record.parent_of(production)
    return None


def _under_test_root(path: Path) -> bool:
    """Identify temporary locations before a write to the real staff record."""
    import tempfile

    resolved = path.expanduser().resolve()
    return ("test-runs" in resolved.parts
            or any(resolved.is_relative_to(root.resolve()) for root in (Path(tempfile.gettempdir()), Path("/tmp"))))


def _location_paths(row: StaffRow) -> tuple[Path, ...]:
    return tuple(location.path for location in (row.doc, row.worktree, row.launch_folder)
                 if isinstance(location, (LiveDoc, WrappedDoc, PresentWorktree, RemovedWorktree, SessionLaunchFolder)))


def _retired_test_model_keys(previous: StaffSnapshot, rows: Sequence[StaffRow]) -> frozenset[str]:
    """Keep the model keys of removed test members."""
    from scripts.lib import registry_rows

    enrolled = {row.id for row in rows}
    test_keys: set[str] = set()
    live_keys: set[str] = set()
    for row in previous.all_rows:
        role = base_kind(row.kind)
        if row.id in enrolled or role not in ("producer", "unit"):
            continue
        keys = test_keys if is_test_kind(row.kind) else live_keys
        keys.update(registry_rows.RoleKey(role, (name,), "model").encoded()
                    for name in row.current_and_former_names)
        if role == "unit" and (parent := previous.parent_of(row)) is not None:
            keys.update(registry_rows.RoleKey(role, (parent_name, name), "model").encoded()
                        for parent_name in parent.current_and_former_names for name in row.current_and_former_names)
    return (previous.retired_test_model_keys | test_keys) - live_keys


def _store(rows: list[StaffRow], pending: set[StaffId], previous: StaffSnapshot, *,
           before_replace: Callable[[], None] | None = None) -> None:
    from scripts.lib import atomic_file

    path = _file()
    retained = cast(dict[str, object], _decode(path.read_text(encoding="utf-8"))) if path.exists() else {}
    unknown = [row for row in cast(list[dict[str, object]], retained.get("rows", [])) if row["kind"] not in _KINDS]
    _validate(rows, unknown)
    document: StaffRecord = {"schema": 2, "rows": [row.to_json() for row in rows] + unknown}
    if retained.get("completeness", StaffCompleteness.COMPLETE) != StaffCompleteness.COMPLETE:
        document["completeness"] = StaffCompleteness.INCOMPLETE
    if pending:
        document["pending_retire"] = sorted(pending)
    if previous.retirement_cleanup:
        document["retirement_cleanup"] = _retirement_receipts_json(previous.retirement_cleanup)
    if model_keys := _retired_test_model_keys(previous, rows):
        document["retired_test_model_keys"] = sorted(model_keys)
    if previous.priority_request_proofs:
        document["priority_request_proofs"] = {key.value: outcome
                                               for key, outcome in previous.priority_request_proofs.items()}
    if previous.publication_receipts:
        document["publication_receipts"] = _publication_receipts_json(previous.publication_receipts)
    content = json.dumps(document, indent=2, sort_keys=True) + "\n"
    _retain_refusal_sessions(path, previous, rows)
    if before_replace is None:
        atomic_file.write_text_atomic(path, content)
    else:
        atomic_file.write_text_atomic(path, content, before_replace=before_replace)
    _copy_to_mac()


MAC_COPY_LOCK = "mac-copy.lock"


def _copy_to_mac(*, detached: bool = True) -> None:
    """Send the latest default record under one lock, outside the writing process."""
    import subprocess
    from scripts.agents import remote
    from scripts.lib import peer_reach
    from scripts.production import courier_index

    def send(argv: list[str]) -> subprocess.CompletedProcess[str]:
        sent = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              check=False)
        if sent.returncode in (124, 137):
            raise OSError(f"ssh timed out after {seconds:g} s")
        return sent

    try:
        if "STAFF_FILE" in os.environ or remote.local_machine() != OWNER_MACHINE:
            return
        if detached:
            code = "from scripts.production import staff; staff._copy_to_mac(detached=False)"
            # A retained stderr pipe would make captured CLI callers wait for SSH.
            with _default_file().with_name("mac-copy.log").open("a", encoding="utf-8") as errors:
                _ = subprocess.Popen(
                    [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", code], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True,
                )
            return
        path = _default_file()
        command = '''set -e
directory="$HOME/.local/state/staff"
mkdir -p "$directory"
temporary=$(mktemp "$directory/staff.json.mac-copy.XXXXXXXX")
trap 'rm -f "$temporary"' EXIT
cat > "$temporary"
# A dropped link ends cat with success, so check that the whole record arrived.
python3 -c 'import json, sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$temporary" 2>/dev/null || {
    echo "the record reached the Mac incomplete; the Mac keeps its old record" >&2
    exit 1
}
mv -f "$temporary" "$directory/staff.json"
PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin"
''' + f"program={shlex.quote(courier_index.COURIER_PROGRAM)}\n" + '''if command -v "$program" >/dev/null; then
    "$program" staff-index build --staff "$directory/staff.json" >/dev/null || {
        echo "the Mac has the new record, but no new cargo-courier index" >&2
        exit 1
    }
fi
'''
        seconds = remote.STANDARD_TIME_LIMIT["seconds"]
        machine = remote.other_machine()
        # The holder keeps the lock if the copier exits before SSH.
        result = peer_reach.confirmed_process(machine, (
            "flock", str(path.with_name(MAC_COPY_LOCK)), "sh", "-c",
            'exec timeout -s KILL "$1" ssh -o BatchMode=yes "$3" "$4" < "$2"', "sh", str(seconds), str(path), machine,
        ), command, send)
        if result.returncode:
            reason = " ".join(result.stderr.split()) or f"ssh exited {result.returncode}"
            raise OSError(reason)
    except (OSError, conf.Unusable, subprocess.SubprocessError) as error:
        print(f"staff: Mac copy failed: {' '.join(str(error).split())}", file=sys.stderr)


def worktree_host(name: str) -> str:
    from scripts.agents import remote

    host = name.split(".", 1)[0].casefold()
    machine = remote.machine_alias(host)
    return machine.alias if isinstance(machine, remote.MachineAlias) else host


def same_worktree_host(first: str, second: str) -> bool:
    from scripts.agents import remote
    from scripts.lib import conf

    first_name = first.split(".", 1)[0].casefold()
    second_name = second.split(".", 1)[0].casefold()
    if first_name == second_name:
        return True
    private = bool(_file_override()) and _under_test_root(_file())
    local_owner = (private and sys.platform == "linux"
                   and {first_name, second_name} == {OWNER_MACHINE, remote.local_machine().casefold()})
    # A Linux gate guest uses the owner name in private staff records.
    if local_owner and os.environ.get("GATE_MODULE_TEMP_DIR"):
        return True
    try:
        return worktree_host(first_name) == worktree_host(second_name)
    except conf.Unusable:
        if not private:
            raise
        return local_owner


def _checkout_path(location: PresentWorktree | RemovedWorktree) -> Path:
    from scripts.agents import remote

    if worktree_host(location.machine) == worktree_host(remote.local_machine()):
        return location.path.resolve()
    return Path(os.path.normpath(location.path))


def _claim_holds_worktree(claim: RetirementCheckoutClaim, worktree: PresentWorktree) -> bool:
    return (worktree_host(worktree.machine) == claim.machine
            and (_checkout_path(worktree) == claim.path or worktree.path == claim.recorded_path))


def _require_unclaimed_worktrees(rows: list[StaffRow], original: StaffSnapshot,
                                 cleanup: Mapping[StaffId, RetirementCleanupReceipt]) -> None:
    claims = [(identity, receipt) for identity, receipt in cleanup.items()
              if isinstance(receipt, RetirementCheckoutClaim)]
    if not claims:
        return
    previous = original.rows_by_id
    for row in rows:
        location = row.worktree
        if not isinstance(location, PresentWorktree) or (row.id in previous and previous[row.id].worktree == location):
            continue
        for identity, claim in claims:
            if _claim_holds_worktree(claim, location):
                command = f"agents retire {identity}"
                raise StaffRefused(f"{location.path}: {command} holds this checkout. " +
                                   "The hold ends automatically when that retire finishes.")


def _require_unreserved_identities(rows: list[StaffRow], cleanup: Mapping[StaffId, RetirementCleanupReceipt]) -> None:
    reserved = {member: owner for owner, receipt in cleanup.items() if isinstance(receipt, RetiredUnitCopyCleanup)
                for member in receipt.reserved_ids}
    for row in rows:
        for identity in (row.id, row.current_session):
            if identity in reserved:
                raise StaffRefused(f"{identity}: copy cleanup is pending. Run agents retire {reserved[identity]} again.")


_NO_KEYS: frozenset[str] = frozenset()


def _request_unread(identity: StaffId, previous: StaffId, host: str, restarted: str = "") -> None:
    try:
        from scripts.agents import remote

        if not host:
            print(f"The previous host is unknown for {identity}. Check local transcripts.", file=sys.stderr)
        if not host or same_worktree_host(host, remote.local_machine()):
            _pause_storage().request_unread_delivery(identity, previous, restarted=restarted)
        else:
            # The authority must keep a request if SSH loses the reply.
            _pause_storage().request_unread_delivery(identity, previous, worktree_host(host))
    except (Exception, SystemExit) as error:
        # The staff handoff already committed.
        try:
            send = import_module("scripts.message.send")
            queue_key = cast(Callable[[StaffId], str], send.staff_queue_key)
            report = cast(Callable[[str, str, str], None], send.report_unread_failure)
            report(queue_key(identity), previous, f"Cannot save the request. {error}")
        except (Exception, SystemExit) as failure:
            print(f"Cannot request unread messages for {identity} from {previous}: {error}. "
                  + f"Cannot complete the notice: {failure}", file=sys.stderr)


def recover_after_restart(row: StaffRow) -> None:
    """The stopped process lost the messages that waited in its queue. The session stays the same."""
    from scripts.agents import remote

    _request_unread(row.id, row.current_session, remote.local_machine(), datetime.now(timezone.utc).isoformat())
    if not _can_take_mail(row) or not _courier_members([row]):
        return
    from scripts.production import courier_index

    try:
        mailboxes, mailboxes_to_wake = courier_mailboxes(*_courier_members(local_snapshot().all_rows)), courier_mailboxes(row)
        courier_index.add_wakes(record_path(), mailboxes_to_wake)
        courier_index.start_due(record_path(), mailboxes, mailboxes_to_wake)
    except (OSError, ValueError, StaffRefused) as error:
        courier_index.report_no_start(error)


def forward_unread(identity: StaffId, previous: StaffId, host: str) -> None:
    if _remote(["request-unread", identity, previous], machine=host) is not True:
        raise StaffUnreadable(f"{host} did not confirm the unread message request.")


def _recover_previous_session(row: StaffRow, membership: StaffSnapshot) -> None:
    """Use the previous owner even when the new session uses Codex."""
    owner: RecordedOwnership | LegacyOwnership | OwnerReceipt = row.ownership
    if isinstance(owner, LegacyOwnership):
        owner = next((item for item in reversed(row.owner_receipts)
                      if item.native_session == row.current_session), owner)
    if isinstance(owner, LegacyOwnership):
        host = member_machine(row)
        if not host and base_kind(row.kind) == "worker":
            parent = membership.parent_of(row)
            if parent is not None:
                host = member_machine(parent)
        _request_unread(row.id, row.current_session, host)
    elif owner.family == "claude":
        _request_unread(row.id, row.current_session, owner.host)


def _delivery_owner(row: StaffRow) -> tuple[object, ...]:
    """The facts that an earlier delivery process of this holder used."""
    return (row.current_session, _profile_registry().member_family(row), row.home, member_machine(row),
            isinstance(row.exited, Exited))


def _require_kept_delivery_family(previous: StaffRow, row: StaffRow) -> None:
    """Refuse each staff write that moves a holder to another family. An earlier fault does not stop other writes."""
    family = _profile_registry().member_family(row)
    if previous.id == row.id and _profile_registry().member_family(previous) != family:
        for lock in delivery_locks(row, leaving_for=family):
            raise StaffRefused(lock.refusal)


def _publish_delivery_generations(original: Sequence[StaffRow], proposed: list[StaffRow]) -> None:
    """Give a delivery holder a new number when its owner facts change. A duty never gets the same number again."""
    for index, row in enumerate(proposed):
        generation: int | NoDeliveryGeneration = NoDeliveryGeneration()
        duty = next((value for value in row.duties if value in DELIVERY_FAMILY), None)
        if duty is not None:
            previous = next((member for member in original if duty in member.duties), row)
            _require_kept_delivery_family(previous, row)
            generation = previous.delivery_generation
            if not isinstance(generation, int):
                generation = 1
            elif previous.id != row.id or _delivery_owner(previous) != _delivery_owner(row):
                generation += 1
        if row.delivery_generation != generation:
            proposed[index] = replace(row, delivery_generation=generation)


def _find_courier_members(rows: Iterable[StaffRow]) -> list[StaffRow]:
    """The one rule for the wakes, the restore, their due files, their notices and the scan timer of cargo-courier.

    A row of this machine is a member if cargo-courier owns its mail, or if mail waits in one of its two mailboxes there. Such
    mail stays after a rollback. A wrong machine setting raises `conf.Unusable`.
    """
    from scripts.production import courier_index

    rows = list(rows)
    waiting = courier_index.find_waiting(record_path(), (name for row in rows if row.mailbox_owner is not MailboxOwner.CARGO_COURIER
                                                        for name in courier_mailboxes(row)))
    members = [row for row in rows if row.mailbox_owner is MailboxOwner.CARGO_COURIER
               or waiting and not waiting.isdisjoint(courier_mailboxes(row))]
    if not members:
        return []
    from scripts.agents import remote

    # The comparison of two machines reads the settings, so each name needs only one.
    here = {name: same_worktree_host(name, remote.local_machine()) for name in {member_machine(row) for row in members}}
    return [row for row in members if here[member_machine(row)]]


def _courier_members(rows: Iterable[StaffRow]) -> list[StaffRow]:
    """The same members, or none and one line on stderr for a wrong machine setting."""
    from scripts.lib import conf
    from scripts.production import courier_index

    try:
        return _find_courier_members(rows)
    except conf.Unusable as error:
        courier_index.report_no_start(error)
        return []


def check_courier_work() -> None:
    """The cargo-courier work of the scan timer: build an index that a staff write left failed or old, and send owed notices.

    It starts no wake and no restore. It reads only the record of this machine, and it waits for no staff write.
    """
    from scripts.agents import worker_lifecycle
    from scripts.production import courier_index

    if _file_override():
        return
    path, index_notice = _file(), None
    if courier_index.needs_build(path):
        # A staff writer that holds the lock builds the index itself.
        with (suppress(BlockingIOError), _record_lock_path(path).open("a", encoding="utf-8") as lock,
              _release_staff_lock_on_exit(lock)):
            worker_lifecycle.acquire_flock(lock, mode=fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A writer can build the index before this process has the lock.
            if courier_index.needs_build(path):
                index_notice = courier_index.refresh_with_notice(path)
    deadline = time.monotonic() + courier_index.NOTICE_WAIT_SECONDS
    try:
        # A wrong machine setting must stop here: an empty list removes the due files.
        members = _find_courier_members(local_snapshot().all_rows)
        courier_index.send_due_notices(path, courier_mailboxes(*members), deadline)
    finally:
        # The index notice runs beside the others. A failed send is tried again after the notice pause.
        _ = courier_index.ends_well(index_notice, deadline)


def needs_courier_scan() -> bool:
    """True when the scan timer must run for cargo-courier on this machine.

    The machine that writes the staff record always needs it, because each later staff write can leave work.
    Another machine needs it only for its own members.
    """
    from scripts.lib import conf
    from scripts.production import courier_index

    if _file_override():
        return False
    try:
        return is_owner() or bool(_find_courier_members(local_snapshot().all_rows))
    except conf.Unusable as error:
        courier_index.report_no_start(error)
        return False
    except StaffUnreadable:
        # The caller reads the record next and reports its fault.
        return False


def courier_mailboxes(*rows: StaffRow) -> list[str]:
    """The mailbox names of cargo-courier for each row: its staff mailbox, and the mailbox of its current conversation."""
    names: list[str] = []
    for row in rows:
        names.append(f"staff-{row.id}")
        if row.current_session:
            prefix = "codex" if _profile_registry().conversation_family(row) == "codex" else "session"
            names.append(f"{prefix}-{row.current_session}")
    return names


def _can_take_mail(row: StaffRow) -> bool:
    return isinstance(row.paused, Active) and isinstance(row.exited, Active)


def _mailboxes_to_wake(original: StaffSnapshot, proposed: Sequence[StaffRow]) -> list[str]:
    """The mailboxes of the members that cargo-courier can deliver to after this write, but not before it in the same session.

    A change of the owner also wakes them. After a rollback, only a member with waiting mail is in the list.
    """
    ready = [row for row in _courier_members(proposed) if _can_take_mail(row)]
    if not ready:
        return []
    before = {row.id: (row.current_session, row.mailbox_owner)
              for row in _courier_members(original.all_rows) if _can_take_mail(row)}
    return courier_mailboxes(*(row for row in ready if before.get(row.id) != (row.current_session, row.mailbox_owner)))


def _staff_transaction(
        edit: Callable[[list[StaffRow], set[StaffId], dict[StaffId, RetirementCleanupReceipt],
                        dict[PriorityRequestKey, PriorityRequestOutcome]], _Result],
        *,
        publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE,
        publication_outcome: PublicationOutcome = PublicationOutcome.COMMITTED,
        before_replace: Callable[[], None] | None = None, report_unchanged: bool = True,
        profile_operation: str = "", check_profile_fence: Callable[[], bool] | None = None,
        publication_ready: Callable[[_Result], bool] | None = None,
        cleared_test_model_keys: frozenset[str] = _NO_KEYS) -> _Result:
    from scripts.lib import atomic_file
    from scripts.agents import worker_lifecycle
    from scripts.production import courier_index

    path = _file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _record_lock_path(path).open("a", encoding="utf-8") as lock, _release_staff_lock_on_exit(lock):
            worker_lifecycle.acquire_flock(lock)
            for temporary in path.parent.glob(f".{path.name}.*"):
                temporary.unlink()
            original = _load(initial=True)
            proposed = list(original.all_rows)
            pending = set(original.pending_retire)
            cleanup = dict(original.retirement_cleanup)
            proofs = dict(original.priority_request_proofs)
            receipts = dict(original.publication_receipts)
            if isinstance(publication, StaffPublication):
                receipt = StaffPublicationReceipt(publication.purpose, publication_outcome)
                prior_publication = receipts.setdefault(publication.operation, receipt)
                if prior_publication != receipt:
                    raise StaffRefused(f"{publication.operation}: staff publication was {prior_publication.outcome}")
            result = edit(proposed, pending, cleanup, proofs)
            returned = proposed.index(result) if isinstance(result, StaffRow) and result in proposed else None
            _publish_delivery_generations(original.all_rows, proposed)
            if returned is not None:
                result = cast(_Result, cast(object, proposed[returned]))
            for row in original.all_rows:
                if not (row.duties or row.unknown_duties):
                    continue
                current = _row_by_id(proposed, row.id)
                was_current = _current_staff_row(row)
                if current is None or (was_current and not _current_staff_row(current)):
                    _require_known_retirement_duties(row)
                if row.duties and was_current:
                    if current is None or (current.duties and not _current_staff_row(current)):
                        raise StaffRefused(f"{row.name}: move its duties before retirement. Run agents retire {row.id} --duty-to <staff>.")
            if isinstance(publication, StaffPublication):
                if publication.operation in original.publication_receipts:
                    if proposed != list(original.all_rows):
                        raise StaffRefused(f"{publication.operation}: a replay cannot change the staff record")
                elif publication_ready is not None and not publication_ready(result):
                    del receipts[publication.operation]
            if proposed != list(original.all_rows) and (check_profile_fence is None or check_profile_fence()):
                _require_unfenced_staff(original.all_rows, proposed, profile_operation)
            _require_unclaimed_worktrees(proposed, original, cleanup)
            _require_unreserved_identities(proposed, cleanup)
            updated = original
            if updated.retired_test_model_keys & cleared_test_model_keys:
                updated = replace(updated, retired_test_model_keys=updated.retired_test_model_keys - cleared_test_model_keys)
            if path.resolve() == _default_file().resolve():
                previous = {row.id: row for row in original.all_rows}
                for row in proposed:
                    if previous.get(row.id) != row:
                        for location in _location_paths(row):
                            if _under_test_root(location):
                                raise StaffRefused(f"test-root path cannot enter the real staff record: {location}")
                        # The fixture backend uses UUID version 5; native backends use versions 4 and 7.
                        if any(identity[14:15] == "5" for identity in (row.id, row.current_session)):
                            raise StaffRefused("fixture runtime id cannot enter the real staff record")
            proposed.sort(key=lambda row: row.id)
            # Row equality ignores the unknown fields, and the mailbox owner is the one of them that a writer changes.
            mailbox_owners_unchanged = ([row.mailbox_owner for row in proposed]
                                        == [row.mailbox_owner for row in original.all_rows])
            mailboxes_to_wake: list[str] = []
            if (original.schema == 2 and original.current_sessions_recorded and proposed == list(original.all_rows)
                    and mailbox_owners_unchanged and pending == set(original.pending_retire) and cleanup == original.retirement_cleanup
                    and proofs == original.priority_request_proofs and receipts == original.publication_receipts
                    and updated is original):
                # A prior replace may have succeeded before its folder sync failed.
                atomic_file.sync_folder(path.parent)
                # This branch does not store a change of the other unknown fields.
                proposed = list(original.all_rows)
                if report_unchanged:
                    print("unchanged", file=sys.stderr)
            else:
                # Before the store, so that a stop after it does not lose a wake.
                mailboxes_to_wake = _mailboxes_to_wake(original, proposed)
                courier_index.add_wakes(path, mailboxes_to_wake)
                _store(proposed, pending, replace(updated, retirement_cleanup=cleanup, priority_request_proofs=proofs,
                                                  publication_receipts=receipts),
                       before_replace=before_replace)
            # In the lock, so that an older index never replaces a newer one.
            courier_index.refresh(path)
        if members := _courier_members(proposed):
            courier_index.start_due(path, courier_mailboxes(*members), mailboxes_to_wake)
        # Only a committed replacement of an existing session needs recovery.
        for member in proposed:
            prior = original.rows_by_id.get(member.id)
            if prior is not None and prior.current_session != member.current_session:
                _recover_previous_session(prior, original)
        return result
    except worker_lifecycle.OperationDeadlineExpired:
        raise
    except OSError as error:
        if isinstance(error, StaffUnreadable):
            raise
        raise StaffUnreadable(f"cannot write staff record: {error}") from error


def clear_retired_test_model_keys(keys: frozenset[str]) -> None:
    """Clear evidence for model rows that cleanup removed."""
    if keys:
        _staff_transaction(lambda _rows, _pending, _cleanup, _proofs: None, report_unchanged=False,
                           cleared_test_model_keys=keys)


def _record_transaction(
        edit: Callable[[list[StaffRow], set[StaffId], dict[StaffId, RetirementCleanupReceipt]], _Result],
        *,
        before_replace: Callable[[], None] | None = None, report_unchanged: bool = True) -> _Result:
    return _staff_transaction(lambda rows, pending, cleanup, _proofs: edit(rows, pending, cleanup),
                              before_replace=before_replace,
                              report_unchanged=report_unchanged)


def _transaction(edit: Callable[[list[StaffRow]], _Result], *,
                 publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE,
                 before_replace: Callable[[], None] | None = None) -> _Result:
    return _staff_transaction(lambda rows, pending, cleanup, proofs: edit(rows), publication=publication,
                              before_replace=before_replace)


@dataclass(frozen=True)
class PeerStaffPublication:
    operation: UUID
    machine: str
    locations: tuple[Path, ...]
    root: Path
    destination: Path

    def encode(self) -> str:
        return json.dumps([str(self.operation), self.machine, list(map(str, self.locations)),
                           str(self.root), str(self.destination)])

    @classmethod
    def decode(cls, value: str) -> PeerStaffPublication:
        fields = _decode(value)
        if isinstance(fields, list):
            match cast(list[object], fields):
                case [str() as operation, str() as machine, locations, str() as root, str() as path]:
                    try:
                        return cls(UUID(operation), machine, _decode_publication_paths(machine, locations),
                                   Path(root), Path(path))
                    except ValueError as error:
                        raise StaffRefused("invalid peer publication proof") from error
                case _:
                    pass
        raise StaffRefused("invalid peer publication proof")


def _decode_publication_paths(machine: str, value: object) -> tuple[Path, ...]:
    if not isinstance(value, list):
        raise StaffRefused("invalid staff publication locations")
    paths: list[Path] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise StaffRefused("invalid staff publication location")
        path = Path(item)
        _location(machine, path)
        paths.append(path)
    if not paths:
        raise StaffRefused("staff publication needs a location")
    return tuple(paths)


_peer_staff_publication: ContextVar[PeerStaffPublication | OrdinaryStaffWrite] = ContextVar(
    "peer_staff_publication", default=ORDINARY_STAFF_WRITE)


class _PublicationName(Protocol):
    @property
    def root(self) -> Path: ...

    @property
    def path(self) -> Path: ...


class _PublicationReservation(Protocol):
    @property
    def operation(self) -> UUID: ...

    @property
    def purpose(self) -> str: ...

    @property
    def protected_names(self) -> tuple[_PublicationName, ...]: ...


class _PublicationFiles(Protocol):
    def PublicationName(self, root: Path, path: Path, /) -> _PublicationName: ...
    def publication_names(self, paths: tuple[Path, ...], /) -> tuple[_PublicationName, ...]: ...
    def checkout_publication_names(self, checkout: Path, /, *,
                                   verify_assignments: bool = False) -> tuple[_PublicationName, ...]: ...
    def hold_checkout_publication(self, *checkouts: Path) -> AbstractContextManager[None]: ...
    def hold_publication_names(self, names: tuple[_PublicationName, ...], /, *,
                               wait: bool) -> AbstractContextManager[object]: ...
    def reserve_publication(self, operation: UUID, purpose: str, names: tuple[_PublicationName, ...],
                            destination: _PublicationName, /, *,
                            destination_is_managed: bool = True) -> _PublicationReservation: ...
    def pending_publication(self, purpose: str, names: tuple[_PublicationName, ...], /, *,
                            operation: UUID | None = None) -> _PublicationReservation | None: ...
    def held_publications(self) -> tuple[_PublicationReservation, ...]: ...
    def settle_publication(self, reservation: _PublicationReservation, /) -> None: ...
    def publication_proof(self, operation: UUID, purpose: str, destination: _PublicationName,
                          names: tuple[_PublicationName, ...], /, *,
                          destination_is_managed: bool = True) -> object: ...


def _publication_files() -> _PublicationFiles:
    return cast(_PublicationFiles, cast(object, import_module("scripts.lib.build_folders")))


def _publication_purpose(command: Sequence[str]) -> str:
    from hashlib import sha256

    return sha256(json.dumps(tuple(command)).encode()).hexdigest()


def _destination_name(files: _PublicationFiles, path: Path) -> tuple[_PublicationName, bool]:
    names = files.publication_names((path,))
    if names:
        return next((name for name in names if name.path == path), names[0]), True
    resolved = path.resolve()
    return files.PublicationName(resolved.parent, resolved), False


def _staff_publication_proof(peer: PeerStaffPublication, purpose: str) -> StaffPublication:
    from scripts.agents import remote

    if same_worktree_host(remote.local_machine(), peer.machine):
        try:
            files = _publication_files()
            destination = files.PublicationName(peer.root, peer.destination)
            names = _names_for_paths(files, peer.locations)
            expected, managed = _destination_name(files, peer.locations[-1])
            if destination != expected:
                raise StaffRefused("the staff publication proof does not name the new assignment")
            _ = files.publication_proof(peer.operation, purpose, destination, names, destination_is_managed=managed)
        except (OSError, ValueError) as error:
            raise StaffRefused(str(error)) from error
    elif _remote(["publication-proof", peer.encode(), purpose], machine=peer.machine) != str(peer.operation):
        raise StaffRefused("the checkout host did not confirm the staff publication")
    return StaffPublication(peer.operation, purpose)


def _names_for_paths(files: _PublicationFiles, paths: tuple[Path, ...], *,
                     verify_assignments: bool = True) -> tuple[_PublicationName, ...]:
    try:
        return tuple(dict.fromkeys(name for path in paths
                                   for name in files.checkout_publication_names(
                                       path, verify_assignments=verify_assignments)))
    except (OSError, ValueError) as error:
        raise StaffRefused(str(error)) from error


def _recovery_names(
    *locations: SessionLaunchFolder | PresentWorktree | RemovedWorktree | WorktreeUnfilled,
) -> tuple[_PublicationName, ...]:
    from scripts.agents import remote

    local = remote.local_machine()
    paths = tuple(location.path for location in locations if not isinstance(location, WorktreeUnfilled)
                  and same_worktree_host(location.machine, local))
    return _names_for_paths(_publication_files(), paths, verify_assignments=False)


def _require_publication_owner() -> None:
    try:
        reply = _remote(["--publication", "", "show", "--snapshot", "--gzip"])
    except StaffUnreadable as error:
        raise StaffRefused("the staff owner did not confirm publication support") from error
    if not isinstance(reply, dict) or cast(dict[str, object], reply).get("completeness") != StaffCompleteness.COMPLETE:
        raise StaffRefused("the staff owner did not confirm a complete publication snapshot")


def _require_unmanaged_peer(machine: str, paths: tuple[Path, ...]) -> None:
    try:
        reply = _remote(["publication-unmanaged", machine, json.dumps(list(map(str, paths)))], machine=machine)
    except StaffUnreadable as error:
        raise StaffRefused(f"staff publication requires a verified reservation on each checkout host: {error}") from error
    if reply != "unmanaged":
        raise StaffRefused("the checkout host did not confirm that the locations are unmanaged")


class MissingPublicationReceipt(Enum):
    ABSENT = "no receipt at the staff authority"


def _publication_receipt(publication: StaffPublication) -> tuple[StaffSnapshot, StaffPublicationReceipt | MissingPublicationReceipt]:
    record = authority_snapshot()
    if record.completeness is StaffCompleteness.INCOMPLETE:
        raise StaffUnreadable("the staff authority snapshot is incomplete")
    receipt = record.publication_receipts.get(publication.operation)
    if receipt is not None and receipt.purpose != publication.purpose:
        raise StaffRefused("the staff publication refers to a different change")
    return record, receipt if receipt is not None else MissingPublicationReceipt.ABSENT


def _recover_committed_location(purpose: str, pending: _PublicationReservation | None,
                                recover: Callable[[StaffSnapshot], StaffRow | None],
                                *, wait: bool, lock_row: StaffId | None = None) -> StaffRow | None:
    if pending is None:
        return None
    files = _publication_files()
    with (files.hold_publication_names(pending.protected_names, wait=wait),
          row_operation(lock_row) if lock_row is not None else nullcontext()):
        current = files.pending_publication(purpose, pending.protected_names, operation=pending.operation)
        if current is None:
            return None
        if current != pending:
            raise StaffRefused("the saved staff publication changed")
        record, receipt = _publication_receipt(StaffPublication(pending.operation, purpose))
        if not isinstance(receipt, StaffPublicationReceipt) or receipt.outcome is not PublicationOutcome.COMMITTED:
            return None
        result = recover(record)
        if result is None:
            raise StaffUnreadable("the staff authority did not confirm the recovered location")
        files.settle_publication(pending)
        return result


def _settle_finished_publications(files: _PublicationFiles, purpose: str) -> None:
    """Remove the journals of interrupted changes that the staff authority finished. The same change resumes its own."""
    others = [pending for pending in files.held_publications() if pending.purpose != purpose]
    if not others:
        return
    record = authority_snapshot()
    if record.completeness is StaffCompleteness.INCOMPLETE:
        raise StaffUnreadable("the staff authority snapshot is incomplete")
    for pending in others:
        receipt = record.publication_receipts.get(pending.operation)
        if receipt is not None and receipt.purpose == pending.purpose:
            files.settle_publication(pending)


def _cancel_publication(publication: StaffPublication) -> None:
    _staff_transaction(lambda rows, pending, cleanup, proofs: None, publication=publication,
                       publication_outcome=PublicationOutcome.CANCELLED, report_unchanged=False)


def _publish_staff_location(command: list[str], destination: PresentWorktree | RemovedWorktree | SessionLaunchFolder,
                            edit: Callable[[list[StaffRow]], StaffRow], *,
                            previous: PresentWorktree | RemovedWorktree | WorktreeUnfilled = WORKTREE_UNFILLED,
                            prepare: Callable[[], object] | None = None,
                            recover: Callable[[StaffSnapshot], StaffRow | None] | None = None,
                            lock_row: StaffId | None = None, wait: bool = True,
                            unit_process: UnitProcess | None = None,
                            remote_write: Callable[[list[str]], StaffRow] = _remote_row,
                            local_write: Callable[[StaffPublication | OrdinaryStaffWrite], StaffRow] | None = None
                            ) -> StaffRow:
    """Fence a location change before the owner takes the record lock."""
    from scripts.agents import remote

    def write(publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE) -> StaffRow:
        with row_operation(lock_row) if lock_row is not None else nullcontext():
            if local_write is not None:
                return local_write(publication)
            # Check the process after the location checks and before the staff lock.
            before_replace = unit_process.publication_check(destination.machine) if unit_process is not None else None
            return _transaction(edit, publication=publication, before_replace=before_replace)

    purpose = _publication_purpose(command)
    peer = _peer_staff_publication.get()
    paths = (destination.path,) if isinstance(previous, WorktreeUnfilled) else (previous.path, destination.path)
    if isinstance(peer, PeerStaffPublication):
        if (not is_owner() or peer.locations != paths
                or not same_worktree_host(peer.machine, destination.machine)
                or (not isinstance(previous, WorktreeUnfilled)
                    and not same_worktree_host(previous.machine, destination.machine))):
            raise StaffRefused("the staff publication proof does not match the requested locations")
        return write(_staff_publication_proof(peer, purpose))

    files = _publication_files()
    local = remote.local_machine()
    peer_paths: dict[str, tuple[Path, ...]] = {}
    local_paths: list[Path] = []
    locations = (destination,) if isinstance(previous, WorktreeUnfilled) else (previous, destination)
    for location in locations:
        if same_worktree_host(location.machine, local):
            local_paths.append(location.path)
        else:
            peer_paths[location.machine] = (*peer_paths.get(location.machine, ()), location.path)
    names = _names_for_paths(files, tuple(local_paths))
    if peer_paths and names:
        raise StaffRefused("staff publication requires a verified reservation on each checkout host")
    for machine, remote_paths in peer_paths.items():
        _require_unmanaged_peer(machine, remote_paths)
    if not names:
        if prepare is not None:
            _ = prepare()
        return write() if is_owner() else remote_write(command)
    if not is_owner():
        _require_publication_owner()
    with files.hold_publication_names(names, wait=wait):
        if names != _names_for_paths(files, paths):
            raise StaffRefused("the managed output changed during staff publication")
        destination_name, managed = _destination_name(files, destination.path)
        _settle_finished_publications(files, purpose)
        operation = uuid4()
        reservation = files.reserve_publication(operation, purpose, names, destination_name,
                                                 destination_is_managed=managed)
        publication = StaffPublication(reservation.operation, purpose)
        request = PeerStaffPublication(reservation.operation, destination.machine, paths,
                                       destination_name.root, destination_name.path)
        if recover is not None and reservation.operation != operation:
            record, receipt = _publication_receipt(publication)
            if isinstance(receipt, StaffPublicationReceipt) and receipt.outcome is PublicationOutcome.COMMITTED:
                result = recover(record)
                if result is None:
                    raise StaffUnreadable("the staff authority did not confirm the recovered location")
                files.settle_publication(reservation)
                return result
        _ = _staff_publication_proof(request, purpose)
        if prepare is not None:
            _ = prepare()
        try:
            result = (write(publication) if is_owner()
                      else remote_write(["--publication", request.encode(), *command]))
        except StaffRefused:
            _, receipt = _publication_receipt(publication)
            if receipt is MissingPublicationReceipt.ABSENT:
                if is_owner():
                    _cancel_publication(publication)
                else:
                    _ = _remote(["cancel-publication", request.encode(), purpose])
                _, receipt = _publication_receipt(publication)
            if isinstance(receipt, StaffPublicationReceipt) and receipt.outcome is PublicationOutcome.CANCELLED:
                files.settle_publication(reservation)
            raise
        record = authority_snapshot()
        if (record.completeness is StaffCompleteness.INCOMPLETE or record.by_id(result.id) != result
                or record.publication_receipts.get(publication.operation)
                != StaffPublicationReceipt(publication.purpose, PublicationOutcome.COMMITTED)):
            raise StaffUnreadable("the staff authority did not confirm the new location")
        files.settle_publication(reservation)
        return result


def _required(rows: Sequence[StaffRow], staff_id: StaffId) -> StaffRow:
    row = _row_by_id(rows, staff_id)
    if row is None:
        raise StaffNotFound(staff_id)
    return row


def _document_for_owner(rows: list[StaffRow], owner: StaffId,
                        doc: LiveDoc | WrappedDoc) -> LiveDoc | WrappedDoc:
    from scripts.agents import remote

    local = doc.machine == remote.local_machine()
    path = doc.path.resolve() if local else doc.path
    if any(other.id != owner and isinstance(other.doc, LiveDoc | WrappedDoc)
           and other.doc.machine == doc.machine
           and (other.doc.path.resolve() if local else other.doc.path) == path
           for other in rows):
        raise StaffRefused(f"{path}: another staff row already owns this document")
    if not local:
        return doc
    try:
        enrolled = declares_merge_checkout(path.read_text(encoding="utf-8").splitlines())
    except FileNotFoundError:
        return replace(doc, path=path)
    return replace(doc, path=path) if enrolled else doc


@dataclass(frozen=True)
class NativeOwnerStart:
    family: NativeFamily
    host: str
    started_at: datetime

    def encode(self) -> str:
        return json.dumps([self.family, self.host, self.started_at.isoformat()])

    @classmethod
    def decode(cls, value: str) -> NativeOwnerStart:
        parsed = _decode(value)
        if not isinstance(parsed, list) or len(cast(list[object], parsed)) != 3:
            raise StaffRefused("incomplete native owner proof")
        family, host, date = cast(list[object], parsed)
        if (not isinstance(family, str) or family not in ("claude", "codex")
                or not isinstance(host, str) or not host or host != host.strip() or not isinstance(date, str)):
            raise StaffRefused("incomplete native owner proof")
        try:
            started_at = datetime.fromisoformat(date)
        except ValueError as error:
            raise StaffRefused("incomplete native owner proof") from error
        if started_at.utcoffset() is None:
            raise StaffRefused("incomplete native owner proof")
        return cls(family, host, started_at)


@dataclass(frozen=True)
class UnprovedNativeStart:
    """The caller has no proof of the native start."""


UNPROVED_NATIVE_START = UnprovedNativeStart()
_clone_start: ContextVar[NativeOwnerStart | UnprovedNativeStart | Literal["probe"]] = ContextVar(
    "_clone_start", default="probe")


def admission_kind(kind: Kind, name: str, *, parent_kind: Kind | None = None) -> Kind:
    """Choose the kind for a new member."""
    test = is_test_kind(parent_kind) if parent_kind is not None else is_test_kind(kind) or is_test_role(name)
    return staff_kind(base_kind(kind), test=test)


def _admission_member(rows: Sequence[StaffRow], kind: Kind, name: str, parent: ReportsTo | StaffRoot) -> StaffRow | None:
    exact = next((row for row in rows if (row.kind, row.name, row.parent) == (kind, name, parent)), None)
    if exact is not None or is_test_kind(kind):
        return exact
    test_kind = staff_kind(base_kind(kind), test=True)
    return next((row for row in rows if (row.kind, row.name, row.parent) == (test_kind, name, parent)), None)


def _ensure_row(rows: list[StaffRow], kind: Kind, name: str, parent: ReportsTo | StaffRoot, *,
                worktree: PresentWorktree | RemovedWorktree | WorktreeUnfilled = WORKTREE_UNFILLED,
                doc: LiveDoc | WrappedDoc | DocUnfilled = DOC_UNFILLED,
                showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED,
                runtime_id: str = "", unit_type: UnitType | None = None,
                expected_owner: StaffRow | None = None,
                owner_start: NativeOwnerStart | UnprovedNativeStart | Literal["probe"] = UNPROVED_NATIVE_START,
                recover_committed: bool = False) -> StaffRow:
    if isinstance(parent, ReportsTo) and (owner := _row_by_id(rows, parent.id)) is not None:
        kind = admission_kind(kind, name, parent_kind=owner.kind)
    existing = _admission_member(rows, kind, name, parent)
    if existing is not None:
        kind = existing.kind
    elif isinstance(parent, StaffRoot) and base_kind(kind) == "producer":
        kind = admission_kind(kind, name)
    if not is_test_kind(kind):
        expected_owner = None
    if kind != "test_producer":
        start = UNPROVED_NATIVE_START
    elif owner_start == "probe":
        start = _producer_start(runtime_id) if runtime_id else UNPROVED_NATIVE_START
    else:
        start = owner_start
    role = base_kind(kind)
    if unit_type is not None and (role != "unit" or unit_type not in UNIT_TYPES):
        raise StaffRefused(f"{kind}: invalid unit_type")
    if role not in ("unit", "producer") and not isinstance(worktree, WorktreeUnfilled):
        raise StaffRefused(f"{kind} cannot hold worktree")
    if role not in ("showrunner", "producer") and not isinstance(doc, DocUnfilled):
        raise StaffRefused(f"{kind} cannot hold doc")
    if role != "showrunner" and isinstance(showrunner_log, ShowrunnerLog):
        raise StaffRefused(f"{kind} cannot hold showrunner_log")
    if role == "showrunner" and not isinstance(doc, DocUnfilled):
        if existing is not None:
            doc = _document_for_owner(rows, existing.id, doc)
        elif runtime_id:
            doc = _document_for_owner(rows, native_id(runtime_id), doc)
    if existing is not None:
        if existing.awaits_legacy_removal:
            raise StaffRefused(f"{name}: old retirement record; use agents retire {name}")
        if existing.is_live_document_worker and runtime_id and runtime_id != existing.current_session:
            raise StaffRefused(f"{name}: the document job already has a native owner. {DOCUMENT_JOB_STAFF_HELP}")
        if unit_type is not None and existing.unit_type != UnitDetails(unit_type):
            raise StaffRefused(f"{existing.id}: existing unit_type conflicts with admission")
        if not isinstance(worktree, WorktreeUnfilled) and not isinstance(existing.worktree, WorktreeUnfilled) and existing.worktree != worktree:
            raise StaffRefused(f"{existing.id}: existing worktree conflicts with admission")
        if not isinstance(doc, DocUnfilled) and not isinstance(existing.doc, DocUnfilled) and existing.doc != doc:
            raise StaffRefused(f"{existing.id}: existing doc conflicts with admission")
        if (isinstance(showrunner_log, ShowrunnerLog) and isinstance(existing.showrunner_log, ShowrunnerLog)
                and existing.showrunner_log != showrunner_log):
            raise StaffRefused(f"{existing.id}: existing showrunner_log conflicts with admission")
        owner = existing
        if runtime_id and is_test_kind(kind):
            if (recover_committed and expected_owner is not None
                    and existing.current_session == runtime_id != expected_owner.current_session):
                committed = _changed_native_session(expected_owner, native_id(runtime_id), start)
                _check_handoff_owner(existing, committed)
                return existing
            _check_handoff_owner(existing, expected_owner)
            owner = _changed_native_session(existing, native_id(runtime_id), start)
            if isinstance(start, NativeOwnerStart):
                owner = _with_owner_receipt(owner, start.family, start.host, start.started_at)
        elif runtime_id:
            owner = _changed_native_session(existing, native_id(runtime_id), start)
        admitted = replace(owner,
                           worktree=existing.worktree if isinstance(worktree, WorktreeUnfilled) else worktree,
                           doc=existing.doc if isinstance(doc, DocUnfilled) else doc,
                           showrunner_log=showrunner_log if isinstance(showrunner_log, ShowrunnerLog) else existing.showrunner_log)
        rows[rows.index(existing)] = admitted
        return admitted
    if expected_owner is not None:
        raise StaffRefused(f"{expected_owner.id}: owner changed")
    if is_test_kind(kind):
        require_test_name(name, rows)
    if role == "unit":
        validate_unit_name_for_write(name)
        require_available_name(name, rows)
    if not runtime_id:
        raise StaffRefused(f"{kind} {name}: native runtime identity is not proved")
    staff_id = native_id(runtime_id)
    if _row_by_id(rows, staff_id) is not None or any(row.current_session == staff_id for row in rows):
        raise StaffRefused(f"{staff_id}: runtime identity already belongs to another member")
    details = UnitDetails(unit_type or "direct") if role == "unit" else NotUnit()
    row = StaffRow(staff_id, kind, name, parent, worktree, doc, current_session=staff_id, unit_type=details,
                   showrunner_log=showrunner_log)
    if isinstance(start, NativeOwnerStart):
        row = _with_owner_receipt(row, start.family, start.host, start.started_at)
    rows.append(row)
    return row


@dataclass(frozen=True)
class UnitProcess:
    pid: int
    generation: int
    local_probe: Callable[[], bool] | None = field(default=None, repr=False, compare=False)

    def encode(self) -> str:
        return f"{self.pid}:{self.generation}"

    @classmethod
    def decode(cls, value: object) -> UnitProcess | None:
        if value == "":
            return None
        if not isinstance(value, str):
            raise StaffRefused("invalid unit process generation")
        pid, _, generation = value.partition(":")
        if not pid.isascii() or not pid.isdecimal() or not generation.isascii() or not generation.isdecimal():
            raise StaffRefused("invalid unit process generation")
        try:
            process = cls(int(pid), int(generation))
        except ValueError as error:
            raise StaffRefused("invalid unit process generation") from error
        if process.pid <= 1 or process.generation <= 0:
            raise StaffRefused("invalid unit process generation")
        return process

    def publication_check(self, machine: str) -> Callable[[], None] | None:
        from scripts.agents import remote

        if same_worktree_host(remote.local_machine(), machine):
            return self.require_here
        if _remote(["unit-process-proof", machine, self.encode()], machine=worktree_host(machine)) is not True:
            raise StaffRefused("the Codex process generation changed before publication")
        return None

    def require_here(self) -> None:
        probe = self.local_probe if self.local_probe is not None else self.matches_here
        if not probe():
            raise StaffRefused("the Codex process generation changed before publication")

    def matches_here(self) -> bool:
        """Compare one native process generation without reading the pane."""
        try:
            if os.environ.get("HERDR_PLATFORM", sys.platform) == "darwin":
                return self._matches_darwin()
            from scripts.lib import process_stat

            fields = process_stat.process_fields(self.pid, Path(os.environ.get("HERDR_PROC", "/proc")))
            return fields[0] != "Z" and int(fields[19]) == self.generation
        except (OSError, ValueError, IndexError, AttributeError):
            return False

    def _matches_darwin(self) -> bool:
        import ctypes
        import struct

        # PROC_PIDTBSDINFO contains the status, PID and start time.
        layout = struct.Struct("=4xI4xI104xQQ")
        buffer = ctypes.create_string_buffer(layout.size)
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        read = cast(Callable[[int, int, ctypes.c_uint64, object, int], int], library.proc_pidinfo)
        if read(self.pid, 3, ctypes.c_uint64(0), buffer, layout.size) != layout.size:
            return False
        status, pid, seconds, micros = cast(tuple[int, int, int, int], layout.unpack(buffer))
        return pid == self.pid and status != 5 and micros < 1_000_000 and seconds * 1_000_000 + micros == self.generation


def ensure(kind: Kind, *, name: str, parent: ReportsTo | StaffRoot = STAFF_ROOT,
           worktree: PresentWorktree | RemovedWorktree | WorktreeUnfilled = WORKTREE_UNFILLED,
           doc: LiveDoc | WrappedDoc | DocUnfilled = DOC_UNFILLED,
           showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED,
           runtime_id: str = "", unit_type: UnitType | None = None,
           producer_start: NativeOwnerStart | UnprovedNativeStart | Literal["probe"] = "probe",
           expected_owner: StaffRow | None = None, recover_committed: bool = False,
           unit_process: UnitProcess | None = None) -> StaffRow:
    """Admit the identity and its location in the same owner transaction."""
    if kind == "session":
        raise StaffRefused("use create-session to admit a session")
    if expected_owner is not None and not is_test_kind(expected_owner.kind):
        expected_owner = None
    arguments = ["ensure", kind, f"--name={name}", f"--runtime-id={runtime_id}"]
    if unit_type is not None:
        arguments.extend(("--unit-type", unit_type))
    if isinstance(parent, ReportsTo):
        arguments.extend(("--parent", parent.id))
    if not isinstance(worktree, WorktreeUnfilled):
        arguments.extend(("--worktree", worktree.machine, str(worktree.path),
                          "present" if isinstance(worktree, PresentWorktree) else "removed"))
    observed = None
    if unit_process is not None:
        if kind not in ("unit", "test_unit") or not isinstance(worktree, PresentWorktree):
            raise StaffRefused("unit process proof requires a unit with a present worktree")
        arguments.extend(("--unit-process", unit_process.encode()))
        if is_owner():
            observed = _admission_member(_load(initial=True).all_rows, kind, name, parent)
    if not isinstance(doc, DocUnfilled):
        arguments.extend(("--doc", doc.machine, str(doc.path), "live" if isinstance(doc, LiveDoc) else "wrapped"))
    if isinstance(showrunner_log, ShowrunnerLog):
        arguments.append(f"--showrunner-log={showrunner_log.path.as_posix()}")

    def remote_write(command: list[str]) -> StaffRow:
        start = producer_start
        test_producer = kind == "test_producer" or (expected_owner is not None and expected_owner.kind == "test_producer")
        if base_kind(kind) == "producer" and runtime_id and start == "probe":
            if kind == "producer":
                existing = None
                with suppress(StaffAbsent):
                    existing = _admission_member(authority_snapshot().all_rows, kind, name, parent)
                test_producer = (existing.kind if existing is not None else admission_kind(kind, name)) == "test_producer"
            if test_producer:
                start = _producer_start(runtime_id)
        proof = start.encode() if isinstance(start, NativeOwnerStart) else ""
        send_proof = base_kind(kind) == "producer" and (test_producer or isinstance(start, NativeOwnerStart))
        return _remote_handoff([*command, *([f"--producer-start={proof}"] if send_proof else []),
                                *(["--recover-committed"] if recover_committed and expected_owner is not None else [])],
                               expected_owner)

    def edit(rows: list[StaffRow]) -> StaffRow:
        if unit_process is not None:
            existing = _admission_member(rows, kind, name, parent)
            if existing is None or observed is None:
                if existing is not observed:
                    raise StaffRefused(f"{name}: owner changed")
            else:
                _check_unit_owner(existing, observed)
        admitted = _ensure_row(rows, kind, name, parent, worktree=worktree, doc=doc, runtime_id=runtime_id,
                               unit_type=unit_type, showrunner_log=showrunner_log, expected_owner=expected_owner,
                               owner_start=producer_start, recover_committed=recover_committed)
        if unit_process is not None and admitted.kind not in ("unit", "test_unit"):
            raise StaffRefused("unit process proof requires a unit")
        return admitted

    if not isinstance(worktree, WorktreeUnfilled):
        return _publish_staff_location(arguments, worktree, edit, remote_write=remote_write, unit_process=unit_process)
    return _transaction(edit) if is_owner() else remote_write(arguments)


def _clone_command(name: str, identity: StaffId, folder: SessionLaunchFolder | PresentWorktree,
                   home: SessionHome, provenance: ProducerClone | NotAClone) -> list[str]:
    command = (["create-producer-clone", identity, f"--name={name}", "--clone-of", provenance.source]
               if isinstance(provenance, ProducerClone) else ["create-session", identity, f"--name={name}"])
    return [*command, "--machine", folder.machine, "--path", str(folder.path), "--home", str(home.path)]


def _confirmed_clone(record: StaffSnapshot, name: str, identity: StaffId,
                     folder: SessionLaunchFolder | PresentWorktree, home: SessionHome,
                     provenance: ProducerClone | NotAClone) -> StaffRow | None:
    row = record.by_id(identity)
    if row is None or (row.name, row.current_session, row.home, row.clone_of) != (name, identity, home, provenance):
        return None
    if isinstance(folder, SessionLaunchFolder):
        return row if base_kind(row.kind) == "session" and row.launch_folder == folder else None
    return row if base_kind(row.kind) == "producer" and row.worktree == folder else None


def recover_clone_publication(name: str, identity: StaffId, folder: SessionLaunchFolder | PresentWorktree,
                              home: SessionHome, provenance: ProducerClone | NotAClone) -> StaffRow | None:
    """Confirm the saved fork at the staff authority before another admission."""
    purpose = _publication_purpose(_clone_command(name, identity, folder, home, provenance))
    names = _recovery_names(folder)
    files = _publication_files()

    def recover(record: StaffSnapshot) -> StaffRow | None:
        return _confirmed_clone(record, name, identity, folder, home, provenance)

    if row := _recover_committed_location(purpose, files.pending_publication(purpose, names), recover, wait=True):
        return row
    record = authority_snapshot()
    if record.completeness is StaffCompleteness.INCOMPLETE:
        raise StaffUnreadable("the staff authority snapshot is incomplete")
    if row := recover(record):
        if files.pending_publication(purpose, names) is not None:
            raise StaffUnreadable("the saved clone publication is unconfirmed")
        return row
    if any(identity in (row.id, row.current_session) or row.name.casefold() == name.casefold()
           for row in record.all_rows):
        raise StaffRefused(f"{name}: the staff authority row does not match the saved fork")
    return None


def create_session(name: str, identity: str, folder: SessionLaunchFolder, home: SessionHome) -> StaffRow:
    """Admit a root session once, with its launch folder and account."""
    validate_name("session", name)
    if not home.path.is_absolute():
        raise StaffRefused(f"{name}: the session home must be absolute")
    session_id = native_id(identity)
    provenance = NotAClone()
    command = _clone_command(name, session_id, folder, home, provenance)

    def edit(rows: list[StaffRow]) -> StaffRow:
        if any(session_id in (row.id, row.current_session) for row in rows):
            raise StaffRefused(f"{session_id}: runtime identity already belongs to another member")
        row = StaffRow(session_id, "session", name, STAFF_ROOT,
                       current_session=session_id, home=home, launch_folder=folder)
        rows.append(row)
        return row

    def recover(record: StaffSnapshot) -> StaffRow | None:
        return _confirmed_clone(record, name, session_id, folder, home, provenance)

    return _publish_staff_location(command, folder, edit, recover=recover)


def remote_producer_clone(name: str, identity: str, clone_of: ProducerClone, folder: PresentWorktree,
                          home: SessionHome) -> StaffRow:
    """Ask the staff owner to admit a producer clone."""
    if is_owner():
        raise StaffRefused("the local owner must verify the producer creation marker")
    return admit_producer_clone(name, identity, clone_of, folder, home)


def admit_producer_clone(name: str, identity: str, clone_of: ProducerClone, folder: PresentWorktree,
                         home: SessionHome) -> StaffRow:
    """Admit a producer clone in one staff write."""
    start = _clone_start.get()
    if start == "probe":
        start = _producer_start(identity)
    session_id = native_id(identity)

    def edit(rows: list[StaffRow]) -> StaffRow:
        source = _row_by_id(rows, clone_of.source)
        if source is None or base_kind(source.kind) != "producer":
            raise StaffRefused(f"{clone_of.source}: producer clone source is unavailable")
        if any(row.name.casefold() == name.casefold() for row in rows):
            raise StaffRefused(f"{name}: another staff row has this name")
        if any(session_id in (row.id, row.current_session) for row in rows):
            raise StaffRefused(f"{session_id}: runtime identity already belongs to another member")
        clone = StaffRow(session_id, source.kind, name, STAFF_ROOT, worktree=folder,
                         current_session=session_id, home=home, clone_of=clone_of)
        if clone.kind == "test_producer" and isinstance(start, NativeOwnerStart):
            clone = _with_owner_receipt(clone, start.family, start.host, start.started_at)
        rows.append(clone)
        return clone

    command = _clone_command(name, session_id, folder, home, clone_of)

    def remote_write(arguments: list[str]) -> StaffRow:
        if isinstance(start, NativeOwnerStart):
            arguments = [*arguments, f"--producer-start={start.encode()}"]
        return _remote_row(arguments)

    def recover(record: StaffSnapshot) -> StaffRow | None:
        return _confirmed_clone(record, name, session_id, folder, home, clone_of)

    return _publish_staff_location(command, folder, edit, recover=recover, remote_write=remote_write)


def ensure_worker(identity: StaffId, name: str, parent: StaffId) -> StaffRow:
    identity = native_id(identity)
    if not is_owner():
        command = ["ensure-worker", identity, "--name", name, "--parent", parent]
        return _remote_row(command)

    def edit(rows: list[StaffRow]) -> StaffRow:
        return _ensure_row(rows, "worker", name, ReportsTo(parent), runtime_id=identity)

    return _transaction(edit)


def _bind_job_row(row: StaffRow, job_id: str, role: DocumentJobRole, generation: int, *,
                  live_worker: bool = False) -> StaffRow:
    if row.kind != ("worker" if live_worker else "test_worker"):
        raise StaffRefused(f"{row.id}: the worker kind does not match the document job. {DOCUMENT_JOB_STAFF_HELP}")
    binding = DocumentJobBinding.from_json(
        {"job_id": job_id, "role": role, "owner_generation": generation, "live_worker": live_worker})
    if isinstance(row.job_binding, DocumentJobBinding) and row.job_binding != binding:
        raise StaffRefused(f"{row.id}: the worker already has a different document job")
    return replace(row, job_binding=binding)


def bind_document_job(owner: StaffOwner, job_id: str, role: DocumentJobRole) -> ActiveDocumentJob:
    """Bind one document job to a proved worker generation."""
    if not is_owner():
        row = StaffRow.from_json(_remote_owner_write("bind-job", owner.row, {"job_id": job_id, "role": role}))
    else:
        def edit(rows: list[StaffRow]) -> StaffRow:
            row = _required(rows, owner.staff_id)
            _check_current_owner(row, owner)
            changed = _bind_job_row(row, job_id, role, owner.generation, live_worker=row.is_live_document_worker)
            rows[rows.index(row)] = changed
            return changed

        row = _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)
    if not isinstance(row.job_binding, DocumentJobBinding):
        raise StaffUnreadable(f"{row.id}: the job binding is absent")
    return ActiveDocumentJob(row.job_binding, replace(owner, row=row))


@dataclass(frozen=True)
class DocumentJobHost:
    host: str


def _document_job_request_path(caller: StaffId, job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", job_id):
        raise StaffRefused("invalid document job ID")
    return _file().parent / "document-job-requests" / native_id(caller) / f"{job_id}.json"


def document_job_host(caller: StaffId, job_id: str, request_digest: str) -> DocumentJobHost | NoDocumentJob:
    """Read the launch host after checking the saved request identity."""
    if not is_owner():
        fields = {"caller": caller, "job_id": job_id, "request_digest": request_digest}
        saved = _remote(["owner-write", "read-job-host"], input_text=json.dumps(fields))
        if saved == "":
            return NoDocumentJob()
        if isinstance(saved, str) and saved:
            return DocumentJobHost(saved)
        raise StaffUnreadable("invalid document job host receipt")
    try:
        saved = _decode(_document_job_request_path(caller, job_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return NoDocumentJob()
    if isinstance(saved, dict):
        fields = cast(dict[str, object], saved)
        if request_digest and fields.get("request_digest") == request_digest and isinstance(host := fields.get("host"), str):
            return DocumentJobHost(host)
    raise StaffRefused("The saved document job has different inputs.")


def _document_job_plan_paths(value: object) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        paths = cast(Sequence[object], value)
        if all(isinstance(path, str) and Path(path).is_absolute() and os.path.normpath(path) == path for path in paths):
            return tuple(cast(Sequence[str], paths))
    raise StaffRefused("invalid document job plan paths")


def _require_unclaimed_document_paths(request: Path, plan_paths: tuple[str, ...]) -> None:
    for path in request.parent.parent.glob("*/*.json"):
        if not re.fullmatch(r"[0-9a-f]{64}", path.stem) or path == request:
            continue
        if path.with_suffix(".reply.json").is_file():
            continue
        value = _decode(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise StaffUnreadable("invalid document job request")
        saved = cast(dict[str, object], value)
        if conflicts := sorted(set(plan_paths).intersection(_document_job_plan_paths(saved.get("plan_paths", ())))):
            raise StaffRefused(f"An open designer job already owns {conflicts[0]}.")


def reserve_document_job_host(caller: DocumentJobCaller, job_id: str, digest: str, host: str, *, request_digest: str = "",
                              plan_paths: tuple[str, ...] = ()) -> str:
    """Bind this request to a single launch host."""
    address: dict[str, object] = {"caller_address": str(caller.address)} if isinstance(caller, SessionCaller) else {}
    if not is_owner():
        fields: dict[str, object] = {"job_id": job_id, "digest": digest, "host": host, "request_digest": request_digest,
                                     "plan_paths": list(plan_paths)}
        saved = (_remote(["owner-write", "reserve-job"], input_text=json.dumps({**address, **fields}))
                 if isinstance(caller, SessionCaller) else _remote_owner_write("reserve-job", caller, fields))
        if isinstance(saved, str) and saved:
            return saved
        raise StaffUnreadable("invalid document job host receipt")
    from scripts.lib import file_lock
    from scripts.lib.atomic_file import create_text_atomic

    if (not re.fullmatch(r"[0-9a-f]{64}", digest) or not host
            or (request_digest and not re.fullmatch(r"[0-9a-f]{64}", request_digest))):
        raise StaffRefused("invalid document job request")
    if isinstance(caller, StaffRow):
        current = authority_snapshot().by_id(caller.id)
        if (current is None or current.kind != caller.kind or not document_job_caller_kind(current.kind)
                or not isinstance(_resolve_owner(current, current.id), (StaffOwner, LegacyOwner))):
            raise StaffRefused(f"{caller.id}: no verified document job caller. {DOCUMENT_JOB_STAFF_HELP}")
        _check_owner_version(current, caller)
    path = _document_job_request_path(caller.id, job_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    plan_paths = _document_job_plan_paths(plan_paths)
    with file_lock.exclusive(path.parent.parent / "reserve.lock"):
        if not path.exists():
            if plan_paths:
                _require_unclaimed_document_paths(path, plan_paths)
            fields = {"digest": digest, "host": host, "request_digest": request_digest, "plan_paths": list(plan_paths), **address}
            _ = create_text_atomic(path, json.dumps(fields) + "\n")
        saved = _decode(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            fields = cast(dict[str, object], saved)
            if (fields.get("digest") == digest and fields.get("request_digest", "") == request_digest
                    and _document_job_plan_paths(fields.get("plan_paths", ())) == plan_paths
                    and isinstance(saved_host := fields.get("host"), str)):
                return saved_host
    raise StaffRefused("The saved document job has different inputs.")


@dataclass(frozen=True)
class DocumentJobReply:
    status: Literal["completed", "interrupted"]
    text: str

    def fields(self) -> dict[str, object]:
        return {"status": self.status, "text": self.text}

    @classmethod
    def read(cls, value: object) -> DocumentJobReply:
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            status, text = fields.get("status"), fields.get("text")
            if status in ("completed", "interrupted") and isinstance(text, str) and text.strip():
                return cls(status, text)
        raise StaffUnreadable("invalid document job reply")


def _document_job_reply_path(caller: StaffId, job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", job_id):
        raise StaffRefused("invalid document job ID")
    return _file().parent / "document-job-requests" / native_id(caller) / f"{job_id}.reply.json"


def document_job_reply(caller: StaffId, job_id: str) -> DocumentJobReply | NoDocumentJob:
    """Read the saved outcome after the caller moves to another host."""
    if not is_owner():
        saved = _remote(["owner-write", "read-job-reply"], input_text=json.dumps({"caller": caller, "job_id": job_id}))
        return NoDocumentJob() if saved == "pending" else DocumentJobReply.read(saved)
    try:
        return DocumentJobReply.read(_decode(_document_job_reply_path(caller, job_id).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoDocumentJob()


@dataclass(frozen=True)
class DocumentJobHostProof:
    """The reserved launch host proves a reply when no worker row can prove it."""

    host: str
    brief_digest: str


def publish_document_job_reply(caller: StaffId, source: StaffId | DocumentJobHostProof,
                               job_id: str, reply: DocumentJobReply) -> bool:
    """Save the reply from the bound worker or the reserved launch host."""
    if not is_owner():
        fields = {"caller": caller, "job_id": job_id, "reply": reply.fields(),
                  **({"startup_exit": asdict(source)} if isinstance(source, DocumentJobHostProof)
                     else {"native_session": source})}
        return _remote(["owner-write", "publish-job-reply"], input_text=json.dumps(fields)) is True
    from scripts.lib.atomic_file import create_text_atomic

    saved = document_job_reply(caller, job_id)
    if isinstance(saved, DocumentJobReply):
        return saved == reply
    record = authority_snapshot()
    if isinstance(source, DocumentJobHostProof):
        try:
            request = _decode(_document_job_request_path(caller, job_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        if not isinstance(request, dict):
            return False
        fields = cast(dict[str, object], request)
        if fields.get("host") != source.host or fields.get("digest") != source.brief_digest:
            return False
        if "caller_address" not in fields:
            # A caller with a staff row has a worker row that proves a completed reply.
            row = record.by_id(caller)
            if row is None or not document_job_caller_kind(row.kind) or reply.status != "interrupted":
                return False
        if any(isinstance(member.job_binding, DocumentJobBinding) and member.job_binding.job_id == job_id
               for member in record.rows):
            return False
    else:
        resolved = resolve_native_owner(record, source)
        owner = resolved.owner if isinstance(resolved, OwnerStopped) else resolved
        if (not isinstance(owner, StaffOwner) or not isinstance(owner.row.job_binding, DocumentJobBinding)
                or (owner.row.job_binding.job_id, owner.row.job_binding.generation) != (job_id, owner.generation)
                or not owner.row.reports_to(caller)):
            return False
    path = _document_job_reply_path(caller, job_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ = create_text_atomic(path, json.dumps(reply.fields()) + "\n")
    return document_job_reply(caller, job_id) == reply


def publish_document_job(caller: StaffRow, native: StaffId, name: str, home: SessionHome, proof: NativeOwnerStart,
                         job_id: str, role: DocumentJobRole) -> StaffRow:
    """Publish the fresh owner and bind the job in the same transaction."""
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("publish-job", caller, {
            "native_session": native, "name": name, "home": str(home.path), "proof": proof.encode(),
            "job_id": job_id, "role": role,
        }))

    def edit(rows: list[StaffRow]) -> StaffRow:
        parent = _required(rows, caller.id)
        _check_owner_version(parent, caller)
        if (not document_job_caller_kind(parent.kind)
                or not isinstance(_resolve_owner(parent, parent.id), (StaffOwner, LegacyOwner))):
            raise StaffRefused(f"{parent.id}: no verified document job caller. {DOCUMENT_JOB_STAFF_HELP}")
        live_worker = not is_test_kind(parent.kind)
        kind = "worker" if live_worker else "test_worker"
        relationship = ReportsTo(parent.id)
        existing = _row_by_id(rows, native)
        if existing is not None:
            if (existing.kind == kind and existing.name == name and existing.current_session == native
                    and existing.parent == relationship
                    and existing.home == home and existing.ownership == RecordedOwnership(1, proof.family, proof.host)
                    and existing.job_binding == DocumentJobBinding(job_id, role, 1, live_worker=live_worker)):
                return existing
            raise StaffRefused(f"{native}: the native worker already has a staff row")
        if any(member.is_document_worker and isinstance(member.job_binding, DocumentJobBinding)
               and member.job_binding.job_id == job_id for member in rows):
            raise StaffRefused(f"{job_id}: the document job already has a worker. {DOCUMENT_JOB_STAFF_HELP}")
        if live_worker or re.fullmatch(r"[0-9a-f]{64}", job_id):
            if isinstance(document_job_reply(caller.id, job_id), DocumentJobReply):
                raise StaffRefused(f"{job_id}: the document job already has a reply. Repeat the original job command to read the reply.")
            try:
                reservation = _decode(_document_job_request_path(caller.id, job_id).read_text(encoding="utf-8"))
            except FileNotFoundError:
                if live_worker:
                    raise StaffRefused(f"{job_id}: no document job reservation. Repeat the original job command from the caller's session.") from None
            else:
                fields = cast(dict[str, object], reservation) if isinstance(reservation, dict) else {}
                host = fields.get("host")
                if not isinstance(host, str) or not host or not same_worktree_host(host, proof.host):
                    raise StaffRefused(f"{job_id}: the launch host does not match the document job reservation. "
                                       + f"Repeat the original job command on {host or 'the recorded host'}.")
        if _admission_member(rows, kind, name, relationship) is not None:
            raise StaffRefused(f"{name}: the document job slot is already in use")
        row = _ensure_row(rows, kind, name, relationship, runtime_id=native)
        owner = replace(row, home=home, ownership=RecordedOwnership(1, proof.family, proof.host))
        changed = _bind_job_row(owner, job_id, role, 1, live_worker=live_worker)
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def retire_document_job(native: StaffId, job_id: str) -> bool:
    """Remove only the worker that owns this completed native job."""
    if not is_owner():
        return _remote(["owner-write", "retire-job"], input_text=json.dumps({"native_session": native, "job_id": job_id})) is True

    def edit(rows: list[StaffRow]) -> bool | StaffRow:
        row = next((member for member in rows if member.current_session == native), None)
        if row is None:
            return not any(member.is_document_worker and isinstance(member.job_binding, DocumentJobBinding)
                           and member.job_binding.job_id == job_id for member in rows)
        if (not row.is_document_worker
                or not isinstance(row.job_binding, DocumentJobBinding) or row.job_binding.job_id != job_id
                or not isinstance(row.ownership, RecordedOwnership) or row.ownership.generation != row.job_binding.generation):
            return False
        if row.is_live_document_worker and (not isinstance(row.parent, ReportsTo)
                or not isinstance(document_job_reply(row.parent.id, job_id), DocumentJobReply)):
            return False
        rows.remove(row)
        return row

    result = _retirement_transaction(edit, report_unchanged=False)
    return isinstance(result, StaffRow) or result


def set_worker_role(identity: StaffId, role: KnownWorkerRole) -> StaffRow:
    """Record the role of the worker's last launch or dispatch."""
    if not is_owner():
        return _remote_row(["set-worker-role", identity, role.value])
    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        changed = replace(row, role=role)
        rows[rows.index(row)] = changed
        return changed
    return _transaction(edit)


def set_home(identity: StaffId, home: SessionHome, *, only_unknown: bool = False) -> StaffRow:
    """Record the home proved by a pane start."""
    if not is_owner():
        return _remote_row(["set-home", identity, str(home.path), *(["--only-unknown"] if only_unknown else [])])
    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if only_unknown and not isinstance(row.home, HomeUnknown):
            return row
        changed = replace(row, home=home)
        rows[rows.index(row)] = changed
        return changed
    return _transaction(edit)


def set_mailbox_owner(checked: StaffRow, owner: MailboxOwner) -> StaffRow:
    """Record the program that owns the mail of the checked member. Only the staff authority writes it."""
    if not is_owner():
        raise StaffRefused(f"{checked.id}: only the staff authority {OWNER_MACHINE} can write the mailbox owner")

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, checked.id)
        if row.current_session != checked.current_session:
            raise StaffRefused(f"{row.name} ({row.id}): the session changed during the check. Run the command again")
        if row.mailbox_owner != checked.mailbox_owner:
            raise StaffRefused(f"{row.name} ({row.id}): the mailbox owner changed during the check. Run the command again")
        if row.mailbox_owner is owner:
            return row
        fields = {name: value for name, value in row.unknown_fields.items() if name != "mailbox"}
        if owner is MailboxOwner.CARGO_COURIER:
            fields["mailbox"] = owner.value
        changed = replace(row, unknown_fields=fields)
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, _pending, _cleanup: edit(rows), report_unchanged=False)


def set_run(identity: StaffId, run: OpenRun) -> StaffRow:
    """Record the member's open run through the row transaction."""
    if not is_owner():
        row = by_id(identity)
        if row is None:
            raise StaffNotFound(identity)
        return _remote_row(["set-run", row.current_session, str(run.path)])
    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        changed = replace(row, run=run)
        rows[rows.index(row)] = changed
        return changed
    return _transaction(edit)


def clear_run(identity: StaffId, run: Path) -> StaffRow:
    """Clear the pointer only while the member still names this run."""
    if not is_owner():
        row = by_id(identity)
        if row is None:
            raise StaffNotFound(identity)
        return _remote_row(["clear-run", row.current_session, str(run)])
    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if not isinstance(row.run, OpenRun) or row.run.path.resolve() != run.resolve():
            return row
        changed = replace(row, run=NoRun())
        rows[rows.index(row)] = changed
        return changed
    return _transaction(edit)


_KEEP_SESSION_HOME = HomeUnknown()


def _check_owner_version(row: StaffRow, expected: StaffRow) -> None:
    if ((row.id, row.current_session, row.ownership, row.parent, row.exited)
            != (expected.id, expected.current_session, expected.ownership, expected.parent, expected.exited)):
        raise StaffRefused(f"{row.id}: owner changed")


def _check_unit_owner(row: StaffRow, expected: StaffRow) -> None:
    if row.kind not in ("unit", "test_unit") or row.kind != expected.kind or row.owner_receipts != expected.owner_receipts:
        raise StaffRefused(f"{row.id}: owner changed")
    _check_owner_version(row, expected)


def _check_handoff_owner(row: StaffRow, expected: StaffRow | None) -> None:
    if (expected is None and isinstance(row.ownership, LegacyOwnership)
            and not any(key in row.unknown_fields for key in OWNERSHIP_FIELDS)):
        return
    current = _resolve_owner(row, row.id)
    if isinstance(current, OwnerUnproved):
        raise StaffRefused(current.reason)
    if expected is not None:
        _check_owner_version(row, expected)
    elif not isinstance(current, LegacyOwner):
        raise StaffRefused(f"{row.id}: owner observation was not supplied")


def _remote_handoff(arguments: list[str], expected: StaffRow | None) -> StaffRow:
    if expected is None:
        return _remote_row(arguments)
    return StaffRow.from_json(_remote(
        [*arguments, "--expected-owner-stdin"], input_text=json.dumps(expected.to_json())))


def _check_current_owner(row: StaffRow, expected: StaffOwner) -> None:
    current = _resolve_owner(row, row.id)
    if (not isinstance(current, StaffOwner)
            or (current.native_session, current.family, current.host, current.generation, current.parent)
            != (expected.native_session, expected.family, expected.host, expected.generation, expected.parent)):
        raise StaffRefused(f"{row.id}: active owner changed or is unavailable")


def require_current_owner(owner: StaffOwner) -> None:
    """Check the route against the staff authority just before delivery."""
    current = authority_snapshot().by_id(owner.staff_id)
    if current is None:
        raise StaffRefused(f"{owner.staff_id}: no current staff owner")
    _check_current_owner(current, owner)


def delivery_recorded(staff_id: StaffId, delivery_id: str) -> bool:
    """Check a delivery ID before trying any owner of the same staff member."""
    row = authority_snapshot().by_id(staff_id)
    if row is None:
        return False
    receipt = row.delivery_receipts.get(delivery_id)
    return isinstance(receipt, datetime) and row.delivery_settlements.get(delivery_id, receipt) >= _delivery_cutoff(
        datetime.now(timezone.utc))


class DeliveryEvidenceUnavailable(Enum):
    MISSING = "no delivery evidence"
    ROLE_CHANGED = "the staff row is not a current test role"


class DeliverySettlement(Enum):
    USE_ACCEPTANCE = "use the receipt acceptance time"


@dataclass(frozen=True)
class DeliveryReceiptEvidence:
    accepted_at: datetime | UndatedDeliveryReceipt
    settled_at: datetime | DeliverySettlement = DeliverySettlement.USE_ACCEPTANCE

    @property
    def retention_date(self) -> datetime | UndatedDeliveryReceipt:
        return self.settled_at if isinstance(self.settled_at, datetime) else self.accepted_at


type DeliveryEvidence = DeliveryReceiptEvidence | PendingDelivery | DeliveryEvidenceUnavailable


def _saved_delivery_evidence(row: StaffRow | None, delivery_id: str) -> DeliveryEvidence:
    if row is None or not is_test_kind(row.kind):
        return DeliveryEvidenceUnavailable.ROLE_CHANGED
    receipt = row.delivery_receipts.get(delivery_id)
    if receipt is not None:
        return DeliveryReceiptEvidence(receipt, row.delivery_settlements.get(delivery_id, DeliverySettlement.USE_ACCEPTANCE))
    return row.pending_deliveries.get(delivery_id, DeliveryEvidenceUnavailable.MISSING)


def assignment_delivery_evidence(staff_id: StaffId, delivery_id: str) -> DeliveryEvidence:
    """Read the exact delivery evidence, including receipts outside the retention window."""
    return _saved_delivery_evidence(authority_snapshot().by_id(staff_id), delivery_id)


def delivery_evidence_json(evidence: DeliveryEvidence) -> dict[str, object]:
    if isinstance(evidence, DeliveryReceiptEvidence):
        stamp = evidence.accepted_at
        fields: dict[str, object] = {"receipt": stamp.isoformat() if isinstance(stamp, datetime) else ""}
        if isinstance(evidence.settled_at, datetime):
            fields["settled_at"] = evidence.settled_at.isoformat()
        return fields
    if isinstance(evidence, PendingDelivery):
        return {"attempt": evidence.to_json()}
    return {"unavailable": evidence.value}


def read_delivery_evidence(value: object) -> DeliveryEvidence:
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        stamp = fields.get("receipt")
        if set(fields) in ({"receipt"}, {"receipt", "settled_at"}) and isinstance(stamp, str):
            if not stamp and len(fields) == 1:
                return DeliveryReceiptEvidence(UndatedDeliveryReceipt())
            date = datetime.fromisoformat(stamp)
            if date.utcoffset() is not None:
                if len(fields) == 1:
                    return DeliveryReceiptEvidence(date)
                if isinstance(raw := fields["settled_at"], str):
                    settled_at = datetime.fromisoformat(raw)
                    if settled_at.utcoffset() is not None and settled_at >= date:
                        return DeliveryReceiptEvidence(date, settled_at)
        if len(fields) == 1:
            if "attempt" in fields:
                return PendingDelivery.from_json(fields["attempt"])
            unavailable = fields.get("unavailable")
            if isinstance(unavailable, str):
                return DeliveryEvidenceUnavailable(unavailable)
    raise StaffUnreadable("invalid assignment delivery evidence")


def _newer_delivery_attempt(saved: PendingDelivery, current: PendingDelivery) -> bool:
    if saved.matches(current):
        if current.proof != "unproved":
            return (saved.proof == current.proof and isinstance(saved.proof_at, datetime)
                    and (not isinstance(current.proof_at, datetime) or saved.proof_at > current.proof_at))
        return saved.proof != "unproved" or (saved.phase is DeliveryPhase.STARTED and
            (current.phase is DeliveryPhase.PREPARED or (isinstance(saved.started_at, datetime)
                and (not isinstance(current.started_at, datetime) or saved.started_at > current.started_at))))
    return (saved.generation > current.generation or (saved.generation == current.generation
            and isinstance(saved.started_at, datetime) and isinstance(current.started_at, datetime)
            and saved.started_at > current.started_at))


def import_assignment_delivery(staff_id: StaffId, delivery_id: str, saved: DeliveryEvidence) -> DeliveryEvidence:
    """Merge verified delivery evidence into the current test staff row."""
    if not delivery_id:
        raise StaffRefused("assignment delivery id is empty")
    if not is_owner():
        fields = {"staff_id": staff_id, "delivery_id": delivery_id, "evidence": delivery_evidence_json(saved)}
        result = _remote(["owner-write", "import-assignment-delivery"], input_text=json.dumps(fields))
        return read_delivery_evidence(result)

    def edit(rows: list[StaffRow]) -> DeliveryEvidence:
        row = next((member for member in rows if member.id == staff_id), None)
        current = _saved_delivery_evidence(row, delivery_id)
        if row is None or current is DeliveryEvidenceUnavailable.ROLE_CHANGED or isinstance(saved, DeliveryEvidenceUnavailable):
            return current
        if isinstance(saved, PendingDelivery):
            if isinstance(current, DeliveryReceiptEvidence) or (
                    isinstance(current, PendingDelivery) and not _newer_delivery_attempt(saved, current)):
                return current
            if (saved.retention is DeliveryStartRetention.EXPIRE_UNPROVED
                    and isinstance(saved.started_at, datetime) and saved.proof == "unproved"
                    and saved.started_at < _delivery_cutoff(datetime.now(timezone.utc))):
                return current
            rows[rows.index(row)] = replace(row, pending_deliveries={**row.pending_deliveries, delivery_id: saved})
            return saved
        stamp = saved.accepted_at
        if isinstance(current, DeliveryReceiptEvidence):
            current_stamp = current.accepted_at
            current_retention, retention = current.retention_date, saved.retention_date
            if not isinstance(stamp, datetime) or (isinstance(current_stamp, datetime) and current_stamp > stamp):
                return current
            if (current_stamp == stamp and isinstance(current_retention, datetime) and isinstance(retention, datetime)
                    and current_retention >= retention):
                return current
        if isinstance(current, PendingDelivery) and (not isinstance(stamp, datetime) or (
                isinstance(current.started_at, datetime) and current.started_at > stamp)):
            return current
        retention = saved.retention_date
        if isinstance(retention, datetime) and retention < _delivery_cutoff(datetime.now(timezone.utc)):
            return current
        pending = {key: value for key, value in row.pending_deliveries.items() if key != delivery_id}
        settlements = {key: value for key, value in row.delivery_settlements.items() if key != delivery_id}
        if isinstance(saved.settled_at, datetime):
            settlements[delivery_id] = saved.settled_at
        rows[rows.index(row)] = replace(row, delivery_receipts={**row.delivery_receipts, delivery_id: stamp},
                                        delivery_settlements=settlements, pending_deliveries=pending)
        return saved

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def _remote_owner_write(action: str, row: StaffRow, fields: dict[str, object]) -> object:
    return _remote(["owner-write", action], input_text=json.dumps({"expected": row.to_json(), **fields}))


def _check_switch_version(row: StaffRow, expected: StaffRow) -> None:
    _check_owner_version(row, expected)
    if row.kind in LIVE_SWITCH_KINDS:
        # A live member can pause or open a run during its switch. Its row keeps both.
        expected = replace(expected, paused=row.paused, run=row.run)
    if ((row.kind, row.name, row.role, row.paused, row.home, row.worktree, row.run)
            != (expected.kind, expected.name, expected.role, expected.paused,
                expected.home, expected.worktree, expected.run)):
        raise StaffRefused(f"{row.id}: owner changed")


def _refuse_outside_switch(row: StaffRow) -> None:
    if (row.kind not in (*TEST_KINDS, *LIVE_SWITCH_KINDS)
            or (base_kind(row.kind) == "worker" and isinstance(row.role, KnownWorkerRole)
                and row.role.value in ("astra-designer", "astra-reviewer"))):
        raise StaffRefused(f"{row.id}: the member is outside the profile switch")


def _switch_ownership(row: StaffRow) -> RecordedOwnership:
    _refuse_outside_switch(row)
    if not isinstance(row.ownership, RecordedOwnership):
        raise StaffRefused(f"{row.id}: the switch source has no native owner proof")
    return row.ownership


def record_switch_source(expected: StaffRow, family: NativeFamily, host: str, *, started_at: datetime) -> StaffRow:
    """Record the proved owner of the current session before its fence."""
    if is_test_kind(expected.kind):
        return publish_owner(expected, expected.current_session, family, host, started_at=started_at)
    _refuse_outside_switch(expected)
    if not host or host != host.strip() or started_at.utcoffset() is None:
        raise StaffRefused(f"{expected.id}: incomplete native owner proof")
    owner = expected.ownership if isinstance(expected.ownership, RecordedOwnership) else RecordedOwnership(1, family, host)
    if (owner.family, owner.host, owner.fenced) != (family, host, False):
        raise StaffRefused(f"{expected.id}: owner changed")
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("record-switch", expected, {
            "family": family, "host": host, "started_at": started_at.isoformat()}))

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, expected.id)
        if row.ownership == owner:
            _check_switch_version(row, replace(expected, ownership=owner))
            return row
        _check_switch_version(row, expected)
        changed = replace(row, ownership=owner)
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def end_live_switch(expected: StaffRow) -> StaffRow:
    """Return a live row to its existing route after a switch or its way back."""
    if expected.kind not in LIVE_SWITCH_KINDS:
        return expected
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("end-switch", expected, {}))

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, expected.id)
        if isinstance(row.ownership, LegacyOwnership):
            return row
        # The member can pause, move or open a run after the new owner is published.
        if (row.kind, row.current_session, row.ownership) != (expected.kind, expected.current_session, expected.ownership):
            raise StaffRefused(f"{row.id}: owner changed")
        changed = replace(row, ownership=LegacyOwnership())
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def fence_switch_owner(expected: StaffRow, *, new_family: str = "") -> StaffRow:
    """Fence the expected native owner until a verified switch publishes a successor.

    With a new family, a holder of a delivery duty of the other family gets no fence.
    """
    owner = _switch_ownership(expected)
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("fence-switch", expected, {"new_family": new_family}))
    fenced = replace(expected, ownership=replace(owner, fenced=True))

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, expected.id)
        if row.ownership == fenced.ownership:
            _check_switch_version(row, fenced)
            return row
        _check_switch_version(row, expected)
        for lock in delivery_locks(row, leaving_for=new_family) if new_family else ():
            raise StaffRefused(lock.refusal)
        changed = replace(row, ownership=fenced.ownership)
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def switch_native_conflicts(rows: Iterable[StaffRow], member: StaffId, native_session: str) -> bool:
    """Check if another staff row reserves a native ID for a family switch."""
    return any(native_session in (row.id, row.current_session) for row in rows if row.id != member)


def publish_switch_owner(expected: StaffRow, native_session: StaffId, proof: NativeOwnerStart, *,
                         home: SessionHome,
                         code_mode: CodeMode | NoCodeMode | UnchangedCodeMode = UnchangedCodeMode.CURRENT) -> StaffRow:
    """Publish a verified successor, its account and its Code Mode mark as one conditional staff write."""
    owner = _switch_ownership(expected)
    if not owner.fenced:
        raise StaffRefused(f"{expected.id}: the switch source is not fenced")
    _ = native_id(native_session)
    if not proof.host or proof.host != proof.host.strip() or proof.started_at.utcoffset() is None:
        raise StaffRefused(f"{expected.id}: incomplete native owner proof")
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("publish-switch", expected, {
            "native_session": native_session, "proof": proof.encode(), "home": str(home.path),
            **({} if isinstance(code_mode, UnchangedCodeMode) else {"code_mode": isinstance(code_mode, CodeMode)}),
        }))
    receipt = OwnerReceipt(expected.id, native_session, proof.family, proof.host, proof.started_at)
    successor = replace(expected, current_session=native_session, home=home, exited=Active(),
                        ownership=RecordedOwnership(owner.generation + 1, proof.family, proof.host))

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, expected.id)
        # A live row holds no owner receipt. Its session and generation prove the repeat.
        if row.ownership == successor.ownership and (not is_test_kind(row.kind) or receipt in row.owner_receipts):
            _check_switch_version(row, successor)
            return row
        _check_switch_version(row, expected)
        if switch_native_conflicts(rows, row.id, native_session):
            raise StaffRefused(f"{native_session}: runtime identity already belongs to another member")
        changed = replace(row, current_session=native_session, home=home, exited=Active(),
                          ownership=successor.ownership,
                          code_mode=row.code_mode if isinstance(code_mode, UnchangedCodeMode) else code_mode)
        changed = _with_owner_receipt(changed, proof.family, proof.host, proof.started_at)
        rows[rows.index(row)] = changed
        return changed

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


@dataclass(frozen=True)
class DeliveryReservation:
    """Only the holder of this reservation can settle the delivery."""

    staff_id: StaffId
    delivery_id: str
    attempt: PendingDelivery

    def to_json(self) -> dict[str, object]:
        return {"staff_id": self.staff_id, "delivery_id": self.delivery_id, **self.attempt.to_json()}

    @classmethod
    def from_json(cls, value: object) -> DeliveryReservation:
        if not isinstance(value, dict):
            raise StaffUnreadable("invalid delivery reservation")
        fields = cast(dict[str, object], value)
        identity, delivery = fields.get("staff_id"), fields.get("delivery_id")
        if not isinstance(identity, str) or not isinstance(delivery, str):
            raise StaffUnreadable("invalid delivery reservation")
        return cls(StaffId(identity), delivery, PendingDelivery.from_json(fields))


@dataclass(frozen=True)
class DeliveryPending:
    """Transport started and still needs proof of its result."""

    reservation: DeliveryReservation


@dataclass(frozen=True)
class DeliveryRecorded:
    """The staff row records acceptance of this delivery."""


def reserve_delivery(owner: StaffOwner, delivery_id: str) -> DeliveryReservation | DeliveryPending | DeliveryRecorded:
    """Reserve one delivery before transport starts."""
    if not is_owner():
        result = _remote_owner_write("reserve-delivery", owner.row, {"delivery_id": delivery_id})
        if result == "recorded":
            return DeliveryRecorded()
        reservation = DeliveryReservation.from_json(result)
        return DeliveryPending(reservation) if reservation.attempt.phase == DeliveryPhase.STARTED else reservation

    def edit(rows: list[StaffRow]) -> DeliveryReservation | DeliveryPending | DeliveryRecorded:
        row = _required(rows, owner.staff_id)
        if not is_test_kind(row.kind):
            raise StaffRefused(f"{row.id}: no active owner proof")
        position = rows.index(row)
        if row.delivery_receipts or row.pending_deliveries:
            row = _retain_deliveries(row, datetime.now(timezone.utc))
            rows[position] = row
        if delivery_id in row.delivery_receipts:
            return DeliveryRecorded()
        previous = row.pending_deliveries.get(delivery_id)
        if previous is not None and previous.phase == DeliveryPhase.STARTED:
            return DeliveryPending(DeliveryReservation(row.id, delivery_id, previous))
        _check_current_owner(row, owner)
        attempt = PendingDelivery(uuid4().hex, owner.generation, DeliveryPhase.PREPARED)
        rows[position] = replace(row, pending_deliveries={**row.pending_deliveries, delivery_id: attempt})
        return DeliveryReservation(row.id, delivery_id, attempt)

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def start_delivery(reservation: DeliveryReservation, *,
                   retention: DeliveryStartRetention = DeliveryStartRetention.EXPIRE_UNPROVED) -> bool:
    """Mark the current prepared attempt before transport starts."""
    if not is_owner():
        fields = {**reservation.to_json(), "retention": retention}
        return _remote(["owner-write", "start-delivery"], input_text=json.dumps(fields)) is True

    def edit(rows: list[StaffRow]) -> bool:
        row = _required(rows, reservation.staff_id)
        delivery_id = reservation.delivery_id
        owner = _resolve_owner(row, row.id)
        attempt = row.pending_deliveries.get(delivery_id)
        if (attempt is None or attempt.phase != DeliveryPhase.PREPARED or attempt != reservation.attempt
                or not isinstance(owner, StaffOwner) or owner.generation != attempt.generation):
            return False
        started = replace(attempt, phase=DeliveryPhase.STARTED, started_at=datetime.now(timezone.utc), retention=retention)
        rows[rows.index(row)] = replace(row, pending_deliveries={**row.pending_deliveries, delivery_id: started})
        return True

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def mark_delivery_proof(reservation: DeliveryReservation, proof: DeliveryProof) -> bool:
    """Save the outcome of a started transport before settlement."""
    if not is_owner():
        fields = {**reservation.to_json(), "result": proof}
        return _remote(["owner-write", "prove-delivery"], input_text=json.dumps(fields)) is True

    def edit(rows: list[StaffRow]) -> bool:
        row = _required(rows, reservation.staff_id)
        delivery_id = reservation.delivery_id
        if proof == "accepted" and delivery_id in row.delivery_receipts:
            return True
        attempt = row.pending_deliveries.get(delivery_id)
        if (attempt is None or attempt.phase != DeliveryPhase.STARTED or not attempt.matches(reservation.attempt)
                or attempt.proof not in ("unproved", proof)):
            return False
        if attempt.proof == proof:
            return True
        proved = replace(attempt, proof=proof, proof_at=datetime.now(timezone.utc))
        rows[rows.index(row)] = replace(row, pending_deliveries={**row.pending_deliveries, delivery_id: proved})
        return True

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def _delivery_cutoff(now: datetime) -> datetime:
    from scripts.lib import conf

    days = conf.read("staff").number("delivery_receipt_days")
    return now - timedelta(days=days)


def _retain_deliveries(row: StaffRow, now: datetime) -> StaffRow:
    cutoff = _delivery_cutoff(now)
    receipts = {
        key: date
        for key, date in row.delivery_receipts.items()
        if not isinstance(date, UndatedDeliveryReceipt) and row.delivery_settlements.get(key, date) >= cutoff
    }
    settlements = {key: date for key, date in row.delivery_settlements.items() if key in receipts}
    pending = dict(row.pending_deliveries)
    for key, attempt in row.pending_deliveries.items():
        if (attempt.phase == DeliveryPhase.STARTED and attempt.proof == "unproved"
                and attempt.retention is DeliveryStartRetention.EXPIRE_UNPROVED):
            if isinstance(attempt.started_at, UndatedDeliveryStart):
                pending[key] = replace(attempt, started_at=now)
            elif attempt.started_at < cutoff:
                del pending[key]
    return replace(row, delivery_receipts=receipts, delivery_settlements=settlements, pending_deliveries=pending)


def _settle_delivery(reservation: DeliveryReservation, *, accepted: bool) -> bool:
    if not is_owner():
        action = "confirm-delivery" if accepted else "release-delivery"
        return _remote(["owner-write", action], input_text=json.dumps(reservation.to_json())) is True

    def edit(rows: list[StaffRow]) -> bool:
        row = _required(rows, reservation.staff_id)
        delivery_id = reservation.delivery_id
        if accepted and delivery_id in row.delivery_receipts:
            return True
        attempt = row.pending_deliveries.get(delivery_id)
        proof = "accepted" if accepted else "rejected"
        if (attempt is None or not attempt.matches(reservation.attempt)
                or attempt.phase != DeliveryPhase.STARTED or attempt.proof != proof):
            return False
        pending = dict(row.pending_deliveries)
        del pending[delivery_id]
        updated = replace(row, pending_deliveries=pending)
        if accepted:
            now = datetime.now(timezone.utc)
            receipt = now if isinstance(attempt.proof_at, UndatedDeliveryProof) else attempt.proof_at
            updated = _retain_deliveries(replace(updated, delivery_receipts={**row.delivery_receipts, delivery_id: receipt},
                delivery_settlements={**row.delivery_settlements, delivery_id: max(now, receipt)}), now)
        rows[rows.index(row)] = updated
        return True

    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def confirm_delivery(reservation: DeliveryReservation) -> bool:
    """Record proved acceptance even if ownership changed."""
    return _settle_delivery(reservation, accepted=True)


def release_delivery(reservation: DeliveryReservation) -> bool:
    """Remove the reservation after a definite rejection."""
    return _settle_delivery(reservation, accepted=False)


def _with_owner_receipt(row: StaffRow, family: NativeFamily, host: str, started_at: datetime) -> StaffRow:
    if not is_test_kind(row.kind):
        return row
    receipt = OwnerReceipt(row.id, row.current_session, family, host, started_at)
    if receipt in row.owner_receipts:
        return row
    return replace(row, owner_receipts=(*row.owner_receipts, receipt))


def _producer_start(session: str, *,
                    process: SessionProcessGeneration | None = None) -> NativeOwnerStart | UnprovedNativeStart:
    """Read the family and time from a local native launch or its caller."""
    from scripts.agents import remote
    from scripts.herdr import launch_records

    try:
        launch = launch_records.newest_publication(launch_records.record_directory(), (session,))
        if (launch is not None and launch.entry.get("session_id") == session and (process is None
                or (launch.entry.get("pid"), launch.entry.get("proc_start")) == (process.pid, process.start))):
            kind = launch.entry.get("kind")
            if isinstance(kind, str) and kind in ("claude", "codex"):
                return NativeOwnerStart(kind, remote.local_machine(), datetime.fromisoformat(launch.entry["written_at"]))
    except (OSError, ValueError):
        pass
    if process is None and caller_identity() == session:
        family = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
        return NativeOwnerStart(family, remote.local_machine(), datetime.now(timezone.utc))
    return UNPROVED_NATIVE_START


def _changed_native_session(row: StaffRow, native_session: StaffId,
                            start: NativeOwnerStart | UnprovedNativeStart) -> StaffRow:
    owner = row.ownership
    if isinstance(owner, LegacyOwnership):
        return replace(row, current_session=native_session)
    if row.kind in LIVE_SWITCH_KINDS and not row.is_document_worker:
        if native_session == row.current_session:
            return row
        if owner.fenced:
            raise StaffRefused(f"{row.id}: owner transfer is fenced")
        if isinstance(start, NativeOwnerStart) and _records_start_owner(row.kind, start.family):
            return replace(row, current_session=native_session,
                           ownership=RecordedOwnership(owner.generation + 1, start.family, start.host))
        # The recorded proof names the previous session only.
        return replace(row, current_session=native_session, ownership=LegacyOwnership())
    if (native_session == row.current_session and (not isinstance(start, NativeOwnerStart)
            or (owner.family, owner.host, owner.fenced) == (start.family, start.host, False))):
        return row
    if not isinstance(start, NativeOwnerStart):
        raise StaffRefused(f"{row.id}: the new owner has no native proof")
    if worktree_host(owner.host) != worktree_host(start.host) and not owner.fenced:
        raise StaffRefused(f"{row.id}: fence the current owner on {owner.host} before changing hosts")
    generation = owner.generation + 1
    binding = row.job_binding
    if row.is_document_worker and isinstance(binding, DocumentJobBinding) and binding.generation == owner.generation:
        binding = replace(binding, generation=generation)
    changed = replace(row, current_session=native_session, ownership=RecordedOwnership(generation, start.family, start.host),
                      exited=Active(), job_binding=binding)
    return _with_owner_receipt(changed, start.family, start.host, start.started_at) if base_kind(row.kind) == "producer" else changed


def _records_start_owner(kind: Kind, family: NativeFamily) -> bool:
    """Tell whether a start records its owner. A live worker, or a live row that starts on Claude, records none."""
    return is_test_kind(kind) or (kind in ("producer", "showrunner", "unit") and family == "codex")


def publish_owner(expected: StaffRow, native_session: StaffId, family: NativeFamily, host: str, *,
                  started_at: datetime, unit_process: UnitProcess | None = None) -> StaffRow:
    """Publish the proved native owner only if the expected version still holds."""
    if not _records_start_owner(expected.kind, family):
        return expected
    _ = native_id(native_session)
    if not host or host != host.strip() or started_at.utcoffset() is None:
        raise StaffRefused(f"{expected.id}: incomplete native owner proof")
    before_replace = None
    if unit_process is not None:
        if base_kind(expected.kind) != "unit" or family != "codex" or not isinstance(expected.worktree, PresentWorktree):
            raise StaffRefused("unit process proof requires a Codex unit with a present worktree")
        if not same_worktree_host(host, expected.worktree.machine):
            raise StaffRefused("the Codex owner host differs from the worktree host")
    if not is_owner():
        return StaffRow.from_json(_remote_owner_write("publish", expected, {
            "native_session": native_session, "family": family, "host": host, "started_at": started_at.isoformat(),
            **({"unit_process": unit_process.encode()} if unit_process is not None else {})}))

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, expected.id)
        if unit_process is not None:
            _check_unit_owner(row, expected)
            if row.worktree != expected.worktree:
                raise StaffRefused(f"{row.id}: worktree changed")
        elif not _records_start_owner(row.kind, family):
            return row
        else:
            _check_owner_version(row, expected)
        current = _resolve_owner(row, row.id)
        if isinstance(current, OwnerUnproved):
            raise StaffRefused(current.reason)
        if isinstance(current, LegacyOwner) and native_session != row.current_session:
            raise StaffRefused(f"{row.id}: prove the current owner before changing its session")
        previous = row.ownership
        if (isinstance(previous, RecordedOwnership) and not previous.fenced
                and worktree_host(previous.host) != worktree_host(host)):
            raise StaffRefused(f"{row.id}: fence the current owner on {previous.host} before changing hosts")
        if any(native_session in (other.id, other.current_session) for other in rows if other.id != row.id):
            raise StaffRefused(f"{native_session}: runtime identity already belongs to another member")
        if (isinstance(previous, RecordedOwnership) and row.current_session == native_session
                and (previous.family, previous.host, previous.fenced) == (family, host, False)):
            changed = row
        else:
            generation = previous.generation + 1 if isinstance(previous, RecordedOwnership) else 1
            changed = replace(row, current_session=native_session, ownership=RecordedOwnership(generation, family, host),
                              exited=Active())
        if base_kind(row.kind) == "producer":
            changed = _with_owner_receipt(changed, family, host, started_at)
        elif unit_process is not None and is_test_kind(row.kind):
            receipt = OwnerReceipt(row.id, native_session, family, host, started_at, unit_process)
            if receipt not in row.owner_receipts:
                changed = replace(changed, owner_receipts=(*row.owner_receipts, receipt))
        rows[rows.index(row)] = changed
        return changed

    if unit_process is not None:
        before_replace = unit_process.publication_check(host)
        committed = edit([expected])
        current = local_snapshot().by_id(expected.id)
        if (current is not None and current.kind == committed.kind and current.parent == committed.parent
                and current.worktree == committed.worktree and current.current_session == committed.current_session
                and current.ownership == committed.ownership and current.exited == committed.exited
                and current.owner_receipts == committed.owner_receipts):
            if before_replace is not None:
                before_replace()
            return current
    return _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False,
                               before_replace=before_replace)


def update_current_session(old_session: StaffId, new_session: StaffId, *,
                           home: SessionHome | HomeUnknown = _KEEP_SESSION_HOME,
                           expected_owner: StaffRow | None = None,
                           owner_start: NativeOwnerStart | UnprovedNativeStart | Literal["probe"] = "probe",
                           recover_committed: bool = False) -> StaffRow:
    """Publish a proved runtime handoff without changing the member or its links."""
    _ = native_id(new_session)
    if owner_start == "probe":
        owner_start = _producer_start(new_session) if expected_owner is not None else UNPROVED_NATIVE_START
    if not is_owner():
        proof = owner_start.encode() if isinstance(owner_start, NativeOwnerStart) else ""
        return _remote_handoff(["update-current-session", old_session, new_session,
                                *([f"--producer-start={proof}"] if proof else []),
                                *(["--home", str(home.path)] if isinstance(home, SessionHome) else []),
                                *(["--recover-committed"] if recover_committed and expected_owner is not None else [])],
                               expected_owner)
    def edit(rows: list[StaffRow]) -> StaffRow:
        old = (_row_by_id(rows, expected_owner.id) if expected_owner is not None else
               next((row for row in rows if row.current_session == old_session), None))
        destination = next((row for row in rows if row.current_session == new_session), None)
        if old is None:
            if expected_owner is None and destination is not None:
                _check_handoff_owner(destination, None)
                return destination
            if expected_owner is not None:
                raise StaffRefused(f"{expected_owner.id}: owner changed")
            raise StaffNotFound(old_session)
        if expected_owner is not None and expected_owner.current_session != old_session:
            raise StaffRefused(f"{old.id}: owner changed")
        if (recover_committed and expected_owner is not None
                and old.current_session == new_session != old_session):
            committed = _changed_native_session(expected_owner, new_session, owner_start)
            _check_handoff_owner(old, committed)
            if isinstance(home, SessionHome) and old.home != home:
                raise StaffRefused(f"{old.id}: owner changed")
            return old
        _check_handoff_owner(old, expected_owner)
        if old_session == new_session:
            return old
        fixed = _row_by_id(rows, new_session)
        if destination is not None or (fixed is not None and fixed.id != old.id):
            raise StaffRefused(f"{new_session}: runtime identity already belongs to another member")
        changed = replace(_changed_native_session(old, new_session, owner_start),
                          home=home if isinstance(home, SessionHome) else old.home)
        rows[rows.index(old)] = changed
        return changed
    with row_operation(expected_owner.id if expected_owner is not None else old_session):
        return _transaction(edit)


def _transfer_producer_command(identity: StaffId, session: StaffId, home: SessionHome,
                               folder: PresentWorktree) -> list[str]:
    return ["transfer-producer", identity, session, "--home", str(home.path),
            "--machine", folder.machine, "--path", str(folder.path)]


def _pending_transfer(files: _PublicationFiles, row: StaffRow | None, session: StaffId,
                      home: SessionHome, folder: PresentWorktree, purpose: str) -> _PublicationReservation | None:
    names = _recovery_names(row.worktree if row is not None else WORKTREE_UNFILLED, folder)
    if names or row is None or (row.current_session, row.home, row.worktree) != (session, home, folder):
        return files.pending_publication(purpose, names)
    record = authority_snapshot()
    if record.completeness is StaffCompleteness.INCOMPLETE:
        raise StaffUnreadable("the staff authority snapshot is incomplete")
    matches = [pending for operation, receipt in record.publication_receipts.items()
               if receipt.purpose == purpose and receipt.outcome is PublicationOutcome.COMMITTED
               and (pending := files.pending_publication(purpose, names, operation=operation)) is not None]
    if len(matches) > 1:
        raise StaffRefused("several staff publication journals match this transfer")
    return matches[0] if matches else None


@contextmanager
def hold_producer_transfer(row: StaffRow, session: StaffId, home: SessionHome,
                           folder: PresentWorktree) -> Generator[None]:
    """Hold the transfer names before the caller takes the producer row lock."""
    files = _publication_files()
    purpose = _publication_purpose(_transfer_producer_command(row.id, session, home, folder))
    pending = _pending_transfer(files, row, session, home, folder, purpose)
    if pending is not None:
        with files.hold_publication_names(pending.protected_names, wait=False):
            if not is_owner():
                _require_publication_owner()
            yield
        return
    paths = ((row.worktree.path, folder.path) if isinstance(row.worktree, (PresentWorktree, RemovedWorktree))
             else (folder.path,))
    with files.hold_checkout_publication(*paths):
        if not is_owner() and _recovery_names(row.worktree, folder):
            _require_publication_owner()
        yield


def transfer_producer(identity: StaffId, session: StaffId, home: SessionHome, folder: PresentWorktree, *,
                      producer_start: NativeOwnerStart | UnprovedNativeStart | Literal["probe"] = "probe",
                      expected_owner: StaffRow | None = None) -> StaffRow:
    """Give a producer row to a proved conversation: its session, account home and launch folder."""
    _ = native_id(session)
    current = initial_snapshot().by_member_reference(identity)
    previous = current.worktree if current is not None else WORKTREE_UNFILLED
    command = _transfer_producer_command(identity, session, home, folder)
    if not is_owner() and producer_start == "probe":
        observed = expected_owner if expected_owner is not None else _row_in_operation.get(None)
        if observed is not None and observed.id == identity and is_test_kind(observed.kind):
            producer_start = _producer_start(session)

    def remote_write(arguments: list[str]) -> StaffRow:
        test_role = current is not None and is_test_kind(current.kind)
        if test_role and isinstance(producer_start, NativeOwnerStart):
            arguments = [*arguments, f"--producer-start={producer_start.encode()}"]
        return _remote_handoff(arguments, expected_owner if test_role else None)

    def recover(record: StaffSnapshot) -> StaffRow | None:
        row = record.by_id(identity)
        if (row is not None and base_kind(row.kind) == "producer" and not row.awaits_legacy_removal
                and (row.current_session, row.home, row.worktree) == (session, home, folder)):
            if is_test_kind(row.kind):
                committed = expected_owner
                if committed is not None:
                    start = _producer_start(session) if producer_start == "probe" else producer_start
                    committed = _changed_native_session(committed, session, start)
                _check_handoff_owner(row, committed)
            return row
        return None

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if base_kind(row.kind) != "producer" or row.awaits_legacy_removal:
            raise StaffRefused("transfer-producer requires an active producer")
        test_role = is_test_kind(row.kind)
        _check_handoff_owner(row, expected_owner if test_role else None)
        if any(session in (other.id, other.current_session) for other in rows if other.id != row.id):
            raise StaffRefused(f"{session}: runtime identity already belongs to another member")
        if row.worktree != previous:
            raise StaffRefused(f"{identity}: the producer's location changed during transfer")
        start = UNPROVED_NATIVE_START
        if test_role:
            start = _producer_start(session) if producer_start == "probe" else producer_start
            if (isinstance(row.ownership, RecordedOwnership)
                    and worktree_host(row.ownership.host) != worktree_host(folder.machine)
                    and (not isinstance(start, NativeOwnerStart)
                         or worktree_host(start.host) != worktree_host(folder.machine))):
                raise StaffRefused(f"{row.id}: the new owner has no native proof on {folder.machine}")
        changed = replace(_changed_native_session(row, session, start), home=home,
                          worktree=_keep_location_fields(folder, row.worktree))
        if isinstance(row.ownership, LegacyOwnership) and isinstance(start, NativeOwnerStart):
            has_receipt = row.current_session == session and any(
                (receipt.native_session, receipt.family, receipt.host) == (session, start.family, start.host)
                for receipt in row.owner_receipts)
            if not has_receipt:
                changed = _with_owner_receipt(changed, start.family, start.host, start.started_at)
        rows[rows.index(row)] = changed
        return changed
    try:
        if not isinstance(_peer_staff_publication.get(), PeerStaffPublication):
            purpose = _publication_purpose(command)
            pending = _pending_transfer(_publication_files(), current, session, home, folder, purpose)
            result = _recover_committed_location(purpose, pending, recover, wait=False, lock_row=identity)
            if result is not None:
                return result
        return _publish_staff_location(command, folder, edit, previous=previous, lock_row=identity, wait=False,
                                       remote_write=remote_write)
    except BlockingIOError as error:
        raise StaffRefused(str(error)) from error


@dataclass(frozen=True)
class ShowrunnerRole:
    name: str
    parent: StaffId
    doc: LiveDoc
    log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED


@dataclass(frozen=True)
class UnitRole:
    name: str
    parent: StaffId
    worktree: PresentWorktree
    unit_type: UnitType = "direct"


@dataclass(frozen=True)
class ProfileMove:
    parent: ReportsTo | StaffRoot


@dataclass(frozen=True)
class ProfileRename:
    name: str


@dataclass(frozen=True)
class ProfileConversion:
    role: ShowrunnerRole | UnitRole


def _profile_conversion(row: StaffRow) -> ProfileConversion:
    if isinstance(row.parent, ReportsTo):
        if isinstance(row.doc, LiveDoc) and base_kind(row.kind) == "showrunner":
            return ProfileConversion(ShowrunnerRole(row.name, row.parent.id, row.doc, row.showrunner_log))
        if isinstance(row.worktree, PresentWorktree) and isinstance(row.unit_type, UnitDetails):
            return ProfileConversion(UnitRole(row.name, row.parent.id, row.worktree, row.unit_type.value))
    raise ValueError("invalid profile conversion destination")


@dataclass(frozen=True)
class ProfileRestore:
    demotion: str


ProfileDestination = ProfileMove | ProfileRename | ProfileConversion | ProfileRestore


@dataclass(frozen=True)
class ProfilePrepared:
    pass


@dataclass(frozen=True)
class ProfilePublished:
    revision: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", self.revision):
            raise ValueError("a published profile operation requires a confirmed revision")


@dataclass(frozen=True)
class ProfileComplete:
    publication: ProfilePublished


@dataclass(frozen=True)
class ProfileRejected:
    detail: str


class ProfileRowsChanged(ValueError):
    """A conditional profile operation found different rows."""


ProfileStage = ProfilePrepared | ProfilePublished | ProfileComplete | ProfileRejected


class ProfileNoticeState(StrEnum):
    UNSENT = "unsent"
    ACCEPTED = "accepted"
    PLACED = "placed"


@dataclass(frozen=True)
class ProfileRowAbsent:
    pass


@dataclass(frozen=True)
class ProfileRowPresent:
    value: str


type ProfileRowPresence = ProfileRowAbsent | ProfileRowPresent


def profile_row_presence(value: str | None) -> ProfileRowPresence:
    return ProfileRowAbsent() if value is None else ProfileRowPresent(value)


class ProfileRowTransition(NamedTuple):
    section: str
    key: str
    before: ProfileRowPresence
    after: ProfileRowPresence

    def reverse(self) -> ProfileRowTransition:
        return self._replace(before=self.after, after=self.before)

    def encode(self) -> tuple[str, str, str | None, str | None]:
        return (self.section, self.key, self.before.value if isinstance(self.before, ProfileRowPresent) else None,
                self.after.value if isinstance(self.after, ProfileRowPresent) else None)


class _ProfileRegistry(Protocol):
    TEST_UNIT_PROFILE_SCOPE: str

    def registry_path(self) -> Path: ...
    def registry_text(self, registry: Path | None = None) -> str: ...
    def member_family(self, row: StaffRow) -> Literal["claude", "codex", "assigned"]: ...
    def conversation_family(self, row: StaffRow) -> Literal["claude", "codex"]: ...
    def member_profile_keys(self, record: StaffSnapshot, row: StaffRow) -> tuple[str, ...]: ...
    def showrunner_profile_read_keys(self, staff_id: str, named_key: str) -> tuple[str, ...]: ...
    def matches_profile_ownership(self, path: Path, transitions: Sequence[ProfileRowTransition], *, after: bool) -> bool: ...
    def publish_profile_ownership(self, path: Path, transitions: tuple[ProfileRowTransition, ...],
                                  operation: str, members: Sequence[str],
                                  already_published: Callable[[], bool]) -> str: ...


def _profile_registry() -> _ProfileRegistry:
    return cast(_ProfileRegistry, cast(object, import_module("scripts.lib.models_registry")))


@dataclass(frozen=True)
class ProfileMemberChange:
    before: StaffRow
    after: StaffRow
    old_keys: tuple[str, ...]
    new_keys: tuple[str, ...]

    def reverse(self) -> ProfileMemberChange:
        return ProfileMemberChange(self.after, self.before, self.new_keys, self.old_keys)


@dataclass(frozen=True)
class ProfileOperationReceipt:
    identity: str
    destination: ProfileDestination
    members: tuple[ProfileMemberChange, ...]
    parents: tuple[StaffRow, ...]
    staff_revision: str
    registry: Path
    registry_revision: str
    profiles: tuple[ProfileRowTransition, ...]
    stage: ProfileStage = ProfilePrepared()
    notice: ProfileNoticeState = ProfileNoticeState.UNSENT
    approved_rename: bool = False

    @property
    def pending(self) -> bool:
        return isinstance(self.stage, (ProfilePrepared, ProfilePublished))

    @property
    def member_ids(self) -> tuple[StaffId, ...]:
        return tuple(member.before.id for member in self.members)

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(key for member in self.members for key in (*member.old_keys, *member.new_keys))

    def encode(self) -> str:
        match self.destination:
            case ProfileMove(parent):
                kind, destination = "move", parent.id if isinstance(parent, ReportsTo) else ""
            case ProfileRename(name):
                kind, destination = "rename", name
            case ProfileConversion(role):
                kind, destination = "convert", f"{role.parent}/{role.name}/{isinstance(role, ShowrunnerRole)}"
            case ProfileRestore(demotion):
                kind, destination = "restore", demotion
        rejection = ""
        match self.stage:
            case ProfilePrepared():
                stage, revision = "prepared", ""
            case ProfilePublished(revision):
                stage = "published"
            case ProfileComplete(publication):
                stage, revision = "complete", publication.revision
            case ProfileRejected(detail):
                stage, revision, rejection = "rejected", "", detail
        return json.dumps({
            "identity": self.identity, "kind": kind, "destination": destination,
            "members": [(member.before.to_json(), member.after.to_json(), member.old_keys, member.new_keys)
                        for member in self.members],
            "parents": [parent.to_json() for parent in self.parents], "staff_revision": self.staff_revision,
            "registry": str(self.registry), "registry_revision": self.registry_revision,
            "profiles": [row.encode() for row in self.profiles], "stage": stage, "published_revision": revision,
            "notice": self.notice, "rejection": rejection,
            **({"approved_rename": True} if self.approved_rename else {}),
        }) + "\n"

    @classmethod
    def decode(cls, value: object) -> ProfileOperationReceipt:
        fields = cast(dict[str, object], value)
        members = tuple(ProfileMemberChange(StaffRow.from_json(before), StaffRow.from_json(after),
                                            tuple(old_keys), tuple(new_keys))
                        for before, after, old_keys, new_keys in
                        cast(list[tuple[object, object, list[str], list[str]]], fields["members"]))
        parents = tuple(StaffRow.from_json(row) for row in cast(list[object], fields["parents"]))
        approved_rename = fields.get("approved_rename") is True and fields["kind"] == "rename"
        if not members:
            raise StaffRefused("the profile receipt has no members")
        test = is_test_kind(members[0].before.kind)
        if not approved_rename and (any(is_test_kind(row.kind) != test for member in members
                                        for row in (member.before, member.after))
                                    or any(is_test_kind(parent.kind) != test for parent in parents)):
            raise StaffRefused("the profile receipt mixes live and test members")
        after = members[0].after
        match fields["kind"]:
            case "move":
                destination = ProfileMove(after.parent)
            case "rename":
                destination = ProfileRename(after.name)
            case "convert":
                destination = _profile_conversion(after)
            case "restore" if isinstance(fields["destination"], str):
                destination = ProfileRestore(str(fields["destination"]))
            case _:
                raise ValueError("invalid profile destination")
        revision = str(fields["published_revision"])
        match fields["stage"]:
            case "prepared":
                stage = ProfilePrepared()
            case "published":
                stage = ProfilePublished(revision)
            case "complete":
                stage = ProfileComplete(ProfilePublished(revision))
            case "rejected":
                stage = ProfileRejected(str(fields["rejection"]))
            case _:
                raise ValueError("invalid profile stage")
        notice = fields.get("notice", ProfileNoticeState.UNSENT)
        return cls(str(fields["identity"]), destination, members, parents, str(fields["staff_revision"]),
                   Path(str(fields["registry"])), str(fields["registry_revision"]),
                   tuple(ProfileRowTransition(section, key, profile_row_presence(before), profile_row_presence(after))
                         for section, key, before, after in
                         cast(list[tuple[str, str, str | None, str | None]], fields["profiles"])),
                   stage, ProfileNoticeState(str(notice)), approved_rename=approved_rename)


def _profile_receipt_directory() -> Path:
    return _file().with_name(_file().name + "-profiles")


def _profile_receipt_path(identity: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", identity):
        raise StaffRefused(f"{identity}: invalid profile operation ID")
    return _profile_receipt_directory() / f"{identity}.json"


def _read_profile_receipt(path: Path) -> ProfileOperationReceipt:
    try:
        receipt = ProfileOperationReceipt.decode(_decode(path.read_text(encoding="utf-8")))
        if _profile_receipt_path(receipt.identity) != path:
            raise ValueError("receipt ID differs from the file name")
        return receipt
    except (KeyError, TypeError, ValueError, UnicodeError) as error:
        raise StaffUnreadable(f"{path}: invalid profile receipt: {error}") from error


@dataclass(frozen=True)
class UnstartedProfileAttempt:
    identity: str


def _profile_attempt(identity: str, matches: Callable[[ProfileOperationReceipt], bool],
                     ) -> ProfileOperationReceipt | UnstartedProfileAttempt:
    """Find the current attempt from the operation ID in the journal."""
    while (path := _profile_receipt_path(identity)).exists():
        receipt = _read_profile_receipt(path)
        if not matches(receipt):
            raise _profile_conflict(receipt, "profile operation request conflicts")
        if not isinstance(receipt.stage, ProfileRejected):
            return receipt
        identity = hashlib.sha256(f"retry-profile:{receipt.identity}".encode()).hexdigest()[:32]
    return UnstartedProfileAttempt(identity)


def _profile_receipts() -> Generator[ProfileOperationReceipt]:
    for path in _profile_receipt_directory().glob("*.json"):
        yield _read_profile_receipt(path)


def _save_profile_receipt(receipt: ProfileOperationReceipt) -> None:
    from scripts.lib.atomic_file import write_text_atomic

    path = _profile_receipt_path(receipt.identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, receipt.encode(), new_file_mode=0o600)


def _profile_conflict(receipt: ProfileOperationReceipt, detail: str) -> StaffRefused:
    return StaffRefused(f"{detail}: {', '.join(receipt.member_ids)}")


def _profile_aliases(receipt: ProfileOperationReceipt) -> set[str]:
    from scripts.lib.registry_rows import parse_role_key

    # Older receipts omit the model setting from their named keys.
    return {"/".join(parse_role_key(key + ".model" if key.count(".") == 1 else key).components)
            for key in receipt.keys}


def pending_profile_owner(keys: Sequence[str], identity: StaffId, selector: str = "", *,
                          operation: str = "", test_destination_only: bool = False) -> tuple[StaffId, ...]:
    """Return the IDs whose profile change holds this address."""
    if not is_owner():
        request: list[object] = [keys, identity, selector, operation]
        if test_destination_only:
            request.append(True)
        value = _remote(["profile-operation", "read-fence"],
                        input_text=json.dumps(request))
        return tuple(StaffId(item) for item in cast(list[str], value))
    if test_destination_only:
        destinations = {*keys, *(key.removesuffix(".model") for key in keys)}
        return tuple(dict.fromkeys(member.after.id for receipt in _profile_receipts()
                                  if receipt.pending and receipt.identity != operation
                                  for member in receipt.members if member.after.kind == "test_unit"
                                  and destinations.intersection(member.new_keys)))
    return tuple(dict.fromkeys(member_id for receipt in _profile_receipts()
                              if receipt.pending and receipt.identity != operation
                                   and (identity in receipt.member_ids or receipt.keys.intersection(keys)
                                   or receipt.keys.intersection(key.removesuffix(".model") for key in keys)
                                   or selector and selector in _profile_aliases(receipt))
                              for member_id in receipt.member_ids))


def _profile_staff_fields(row: StaffRow) -> StaffRow:
    """Compare profile ownership by staff ID. Ignore native session changes."""
    return StaffRow(row.id, row.kind, row.name, row.parent, current_session=row.id, worktree=row.worktree,
                    doc=row.doc, showrunner_log=row.showrunner_log, unit_type=row.unit_type,
                    former_names=row.former_names)


def _profile_staff_revision(rows: Sequence[StaffRow]) -> str:
    return hashlib.sha256(json.dumps([row.to_json() for row in rows], sort_keys=True).encode()).hexdigest()


def _profile_children(rows: Sequence[StaffRow], identity: StaffId) -> frozenset[StaffId]:
    return frozenset(row.id for row in rows if row.parent == ReportsTo(identity) and base_kind(row.kind) in {"unit", "showrunner"})


def _profile_cohort(rows: Sequence[StaffRow], receipt: ProfileOperationReceipt) -> tuple[StaffRow, ...]:
    names = {(row.kind, row.name) for member in receipt.members for row in (member.before, member.after)}
    parents = {parent.id for parent in receipt.parents}
    return tuple(sorted((_profile_staff_fields(row) for row in rows
                         if (row.kind, row.name) in names or row.id in parents), key=lambda row: row.id))


def _require_unfenced_staff(previous: Sequence[StaffRow], proposed: Sequence[StaffRow], operation: str) -> None:
    current = {row.id: row for row in previous}
    changed = {row.id: row for row in proposed}
    if not any((before := current.get(identity)) != (after := changed.get(identity))
               and any(row is not None and is_test_kind(row.kind) for row in (before, after))
               and (before is None or after is None or _profile_staff_fields(before) != _profile_staff_fields(after))
               for identity in current.keys() | changed.keys()):
        return
    for receipt in _profile_receipts():
        if receipt.identity == operation or not receipt.pending:
            continue
        main = receipt.members[0]
        has_children = "showrunner" in (base_kind(main.before.kind), base_kind(main.after.kind))
        if (_profile_cohort(previous, receipt) != _profile_cohort(proposed, receipt)
                or has_children and _profile_children(previous, main.before.id) != _profile_children(proposed, main.before.id)):
            raise _profile_conflict(receipt, "profile change pending")


def test_unit_profile_key(identity: StaffId) -> str:
    from scripts.lib.registry_rows import RoleKey

    return RoleKey("unit", (_profile_registry().TEST_UNIT_PROFILE_SCOPE, identity), "model").encoded()


def _staff_profile_keys(row: StaffRow, record: StaffSnapshot) -> tuple[str, ...]:
    from scripts.lib.registry_rows import encode_component

    if base_kind(row.kind) not in ("producer", "showrunner", "unit"):
        return ()
    if row.kind == "test_showrunner":
        return _profile_registry().member_profile_keys(record, row)
    bare = f"{base_kind(row.kind)}.{encode_component(row.name)}.model"
    if base_kind(row.kind) != "unit":
        return (bare,)
    parent = record.parent_of(row)
    if parent is None or base_kind(parent.kind) != "showrunner":
        raise StaffRefused(f"{row.id}: unit profile has no verified showrunner")
    qualified = f"unit.{encode_component(parent.name)}/{encode_component(row.name)}.model"
    if row.kind == "test_unit" and any(unit.name == row.name for unit in active(record, "unit")):
        return _profile_registry().member_profile_keys(record, row)
    return qualified, bare


def has_director_profile(record: StaffSnapshot, directors: Sequence[StaffRow]) -> bool:
    """Check the named settings that follow a director to a new address."""
    from scripts.lib import registry_rows

    saved = registry_rows.role_values(_profile_registry().registry_text())
    return any(("roles", setting) in saved for row in directors for key in _staff_profile_keys(row, record)
               for setting in registry_rows.parse_role_key(key).settings())


def _profile_member_changes(original: StaffSnapshot, desired: StaffSnapshot,
                            member_ids: Sequence[StaffId]) -> tuple[ProfileMemberChange, ...]:
    changes: list[ProfileMemberChange] = []
    for identity in member_ids:
        before, after = original.by_id(identity), desired.by_id(identity)
        assert before is not None and after is not None
        old_keys = _staff_profile_keys(before, original)
        new_keys = _staff_profile_keys(after, desired)
        if before.kind == "test_unit":
            staff_key = test_unit_profile_key(before.id)
            if after.kind == "test_showrunner":
                old_keys = tuple(dict.fromkeys((staff_key, *old_keys)))
            elif len(old_keys) == 2 and len(new_keys) == 1 and new_keys[0] != staff_key:
                # The qualified override takes precedence. The bare override gets the remaining address.
                new_keys = (staff_key, new_keys[0])
        elif before.kind == "test_showrunner":
            registry = _profile_registry()
            old_keys = registry.showrunner_profile_read_keys(identity, old_keys[0])
            if after.kind == "test_showrunner":
                new_keys = registry.showrunner_profile_read_keys(identity, new_keys[0])
        changes.append(ProfileMemberChange(before, after, old_keys, new_keys))
    return tuple(changes)


def _registry_profile_changes(text: str, members: Sequence[ProfileMemberChange],
                              original: StaffSnapshot, desired: StaffSnapshot) -> tuple[ProfileRowTransition, ...]:
    from scripts.lib import registry_rows

    saved = registry_rows.role_values(text)
    wanted = saved.copy()
    targets: set[tuple[str, str]] = set()
    keys = sorted({setting for member in members for key in (*member.old_keys, *member.new_keys)
                   for setting in registry_rows.parse_role_key(key).settings()})
    for member in members:
        old, new = member.old_keys, member.new_keys
        if not old or not new:
            continue
        prior_keys = _profile_registry().member_profile_keys(original, member.before)
        owner_keys = _profile_registry().member_profile_keys(desired, member.after)
        preferred_source = ""
        preferred: set[str] = set()
        if member.before.kind == "test_unit" and member.after.kind == "test_showrunner":
            preferred_source = test_unit_profile_key(member.before.id)
            prior_keys = (*prior_keys, preferred_source)
        destinations = set(new) - set(old)
        if member.before.kind == "test_showrunner":
            prior_keys = _profile_registry().showrunner_profile_read_keys(member.before.id, prior_keys[0])
            if member.after.kind == "test_showrunner":
                # The ID stays with the showrunner when its name changes.
                pairs = tuple((source, new[-1]) for source in old[1:])
                if new[-1] == old[0]:
                    preferred.update(key for key in registry_rows.parse_role_key(old[0]).settings()
                                     if ("roles", key) in saved)
            else:
                preferred_source = old[0]
                pairs = tuple((source, owner_keys[-1]) for source in old)
        elif base_kind(member.before.kind) == "unit" and base_kind(member.after.kind) == "unit":
            primary = new[0]
            if member.before.kind == "test_unit" and primary == test_unit_profile_key(member.before.id):
                destinations.discard(primary)
                retained = {key for key in registry_rows.parse_role_key(primary).settings() if ("roles", key) in saved}
                if retained and len(new) > 1:
                    primary = new[-1]
                else:
                    preferred.update(retained)
            pairs = ((old[0], primary),)
            if member.before.kind == "test_unit" and old == (test_unit_profile_key(member.before.id),):
                # The ID key stays with the same unit.
                pairs = ()
            elif len(old) > 1:
                if member.before.kind == "test_unit" and primary == owner_keys[-1]:
                    preferred_source = old[0]
                pairs = (*pairs, (old[-1], owner_keys[-1]))
        elif base_kind(member.after.kind) == "unit":
            pairs = ((old[0], owner_keys[-1]),)
        else:
            pairs = tuple((source, owner_keys[0]) for source in old)
        for key in destinations:
            if any(("roles", setting) in saved for setting in registry_rows.parse_role_key(key).settings()):
                raise StaffRefused(f"{member.before.id}: destination profile {key} already has a [roles] row")
        for source, target in pairs:
            old_role, new_role = registry_rows.parse_role_key(source), registry_rows.parse_role_key(target)
            for old_key, new_key in zip(old_role.settings(), new_role.settings(), strict=True):
                if ("roles", old_key) not in saved:
                    continue
                if source not in prior_keys:
                    namesakes = [row for row in original.rows
                                 if base_kind(row.kind) == "unit" and row.name == member.before.name]
                    owners = ", ".join(f"{_staff_profile_keys(row, original)[0]} ({row.id})" for row in namesakes)
                    raise StaffRefused(f"ambiguous profile {source}: {owners}")
                if source == target:
                    continue
                _ = wanted.pop(("roles", old_key), None)
                if new_key in preferred:
                    continue
                if source == preferred_source:
                    preferred.add(new_key)
                if ("roles", new_key) in targets:
                    raise StaffRefused(f"{member.before.id}: destination profile {new_key} already has a [roles] row")
                value = saved["roles", old_key]
                if saved.get(("roles", new_key), value) != value:
                    raise ValueError(f"cannot move {old_key}: {new_key} already has a different [roles] row")
                targets.add(("roles", new_key))
                wanted["roles", new_key] = value
    return tuple(ProfileRowTransition(*registry_rows.role_write_address(registry_rows.parse_role_key(key)),
                                      profile_row_presence(saved.get(("roles", key))),
                                      profile_row_presence(wanted.get(("roles", key)))) for key in keys)


def _pending_conversion(identity: StaffId) -> ProfileOperationReceipt | None:
    if not is_owner():
        raw = _remote(["profile-operation", "pending-conversion"], input_text=json.dumps(identity))
        return ProfileOperationReceipt.decode(raw) if raw is not None else None
    return next((receipt for receipt in _profile_receipts() if receipt.pending
                 and receipt.member_ids[0] == identity and isinstance(receipt.destination, ProfileConversion)), None)


def promotion_profiles(original: StaffSnapshot, desired: StaffSnapshot, child: StaffRow,
                       text: str) -> tuple[tuple[ProfileRowTransition, ...], str]:
    """Preview the staff conversion or verify its pending registry changes."""
    from scripts.lib import registry_rows

    receipt = _pending_conversion(child.id)
    if receipt is not None:
        if receipt.destination != _profile_conversion(child):
            raise _profile_conflict(receipt, "another conversion is pending")
        _require_profile_state(original.all_rows, receipt, after=False)
        values = registry_rows.values(text)
        for after in (True, False):
            if all(profile_row_presence(values.get((row.section, row.key))) == (row.after if after else row.before)
                   for row in receipt.profiles):
                return receipt.profiles, receipt.identity
        raise _profile_conflict(receipt, "registry changed during profile operation")
    members = _profile_member_changes(original, desired, (child.id,))
    return _registry_profile_changes(text, members, original, desired), ""


def _tracked_profile_members(original: StaffSnapshot, desired: StaffSnapshot, head: StaffId,
                             destination: ProfileDestination) -> tuple[StaffId, ...]:
    before = original.by_id(head)
    assert before is not None
    children = (row.id for row in original.rows if row.parent == ReportsTo(head)
                and (isinstance(destination, ProfileConversion) and desired.by_id(row.id) != row
                     or isinstance(destination, ProfileRename) and base_kind(before.kind) == "showrunner" and base_kind(row.kind) == "unit"))
    return (head, *children)


def _profile_parents(original: StaffSnapshot, desired: StaffSnapshot,
                     members: Sequence[StaffId]) -> tuple[StaffRow, ...]:
    parents: dict[StaffId, StaffRow] = {}
    for record in (original, desired):
        for identity in members:
            row = record.by_id(identity)
            assert row is not None
            parent = record.parent_of(row)
            if parent is not None and parent.id not in members:
                parents[parent.id] = parent
    return tuple(parents.values())


def record_profile_stage(identity: str, stage: ProfilePublished | ProfileComplete | ProfileRejected) -> None:
    """Record publication or release the profile fence."""
    def edit(rows: list[StaffRow], _pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
        receipt = _read_profile_receipt(_profile_receipt_path(identity))
        if isinstance(receipt.stage, ProfileRejected):
            raise _profile_conflict(receipt, receipt.stage.detail)
        if not receipt.pending or (isinstance(stage, (ProfilePublished, ProfileRejected))
                                   and isinstance(receipt.stage, ProfilePublished)):
            return
        if isinstance(stage, ProfileComplete):
            _require_profile_state(rows, receipt, after=True)
            if not _profile_registry().matches_profile_ownership(receipt.registry, receipt.profiles, after=True):
                raise _profile_conflict(receipt, "registry changed during profile operation")
        _save_profile_receipt(replace(receipt, stage=stage))

    _record_transaction(edit, report_unchanged=False)


def _profile_state(rows: Sequence[StaffRow], receipt: ProfileOperationReceipt, *, after: bool) -> bool:
    current = {row.id: row for row in rows}
    wanted = [change.after if after else change.before for change in receipt.members]
    if not all((saved := current.get(row.id)) is not None and _profile_staff_fields(saved) == _profile_staff_fields(row)
               for row in (*wanted, *receipt.parents)):
        return False
    head = wanted[0]
    if isinstance(receipt.destination, (ProfileConversion, ProfileRestore)):
        children = frozenset(row.id for row in wanted if row.parent == ReportsTo(head.id))
        return _profile_children(rows, head.id) == children
    if isinstance(receipt.destination, ProfileRename) and base_kind(head.kind) == "showrunner":
        return frozenset(row.id for row in rows if row.parent == ReportsTo(head.id) and base_kind(row.kind) == "unit") == (
            frozenset(receipt.member_ids) - {head.id})
    return True


def _require_profile_state(rows: Sequence[StaffRow], receipt: ProfileOperationReceipt, *, after: bool) -> None:
    if not _profile_state(rows, receipt, after=after):
        raise _profile_conflict(receipt, "staff changed during profile operation")


def _profile_staff_after(rows: Sequence[StaffRow], receipt: ProfileOperationReceipt) -> list[StaffRow]:
    changes = {change.before.id: change.after for change in receipt.members}
    return [replace(row, name=after.name, kind=after.kind, parent=after.parent, unit_type=after.unit_type,
                    worktree=after.worktree, doc=after.doc, showrunner_log=after.showrunner_log,
                    former_names=after.former_names)
            if (after := changes.get(row.id)) is not None else row for row in rows]


def _apply_profile_staff(receipt: ProfileOperationReceipt,
                         publication: StaffPublication | OrdinaryStaffWrite) -> StaffRow:
    def edit(rows: list[StaffRow]) -> StaffRow:
        if not _profile_state(rows, receipt, after=True):
            if isinstance(receipt.stage, ProfileComplete):
                _require_profile_state(rows, receipt, after=True)
            _require_profile_state(rows, receipt, after=False)
            rows[:] = _profile_staff_after(rows, receipt)
        return _required(rows, receipt.member_ids[0])

    return _staff_transaction(lambda rows, _pending, _cleanup, _proofs: edit(rows),
                              publication=publication, profile_operation=receipt.identity, report_unchanged=False)


def _recover_profile_operation(receipt: ProfileOperationReceipt,
                               publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE) -> StaffRow:
    registry = _profile_registry()
    path = _profile_receipt_path(receipt.identity)
    receipt = _read_profile_receipt(path)
    if isinstance(receipt.stage, ProfilePrepared):
        _require_profile_state(authority_snapshot().all_rows, receipt, after=False)
        try:
            revision = registry.publish_profile_ownership(
                receipt.registry, receipt.profiles, receipt.identity, receipt.member_ids,
                lambda: not isinstance(_read_profile_receipt(path).stage, ProfilePrepared))
        except ProfileRowsChanged as error:
            record_profile_stage(receipt.identity, ProfileRejected(str(error)))
            raise _profile_conflict(receipt, str(error)) from error
        record_profile_stage(receipt.identity, ProfilePublished(revision))
        receipt = _read_profile_receipt(path)
    if isinstance(receipt.stage, ProfileComplete):
        if isinstance(publication, StaffPublication):
            return _apply_profile_staff(receipt, publication)
        return _required(list(authority_snapshot().all_rows), receipt.member_ids[0])
    if isinstance(receipt.stage, ProfileRejected):
        raise _profile_conflict(receipt, receipt.stage.detail)
    assert isinstance(receipt.stage, ProfilePublished)
    if not registry.matches_profile_ownership(receipt.registry, receipt.profiles, after=True):
        raise _profile_conflict(receipt, "registry changed during profile operation")
    changed = _apply_profile_staff(receipt, publication)
    record_profile_stage(receipt.identity, ProfileComplete(receipt.stage))
    return changed


def _profile_edit(identity: StaffId, destination: ProfileDestination,
                  edit: Callable[[list[StaffRow]], StaffRow], *, operation: str = "",
                  expected_children: tuple[StaffId, ...] = (),
                  publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE) -> StaffRow:
    legacy = False

    def prepare(rows: list[StaffRow], _pending: set[StaffId],
                _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> StaffRow | ProfileOperationReceipt:
        nonlocal legacy
        before = _required(rows, identity)
        named_role = base_kind(before.kind) in ("unit", "showrunner", "producer")
        approved_rename = named_role and isinstance(destination, ProfileRename)
        if not named_role or (isinstance(destination, ProfileMove) and before.kind == "showrunner"):
            legacy = True
            return edit(rows)
        proposed = list(rows)
        after = edit(proposed)
        original = StaffSnapshot(tuple(rows))
        desired = StaffSnapshot(tuple(proposed))
        member_ids = _tracked_profile_members(original, desired, identity, destination)
        parents = _profile_parents(original, desired, member_ids)
        if not approved_rename:
            test = is_test_kind(before.kind)
            directors = tuple(row for row in rows if row.id in member_ids)
            mixed = any(is_test_kind(row.kind) != test for row in (*directors, *parents))
            if mixed or (not test and not operation and not has_director_profile(original, directors)):
                legacy = True
                rows[:] = proposed
                return after
        request = _profile_conversion(after) if isinstance(destination, ProfileConversion) else destination
        if operation:
            attempt = _profile_attempt(operation,
                                       lambda saved: (saved.member_ids[0], saved.destination) == (identity, request))
            if isinstance(attempt, ProfileOperationReceipt):
                return attempt
            attempt_id = attempt.identity
        else:
            attempt_id = uuid4().hex
        for saved in _profile_receipts():
            if not saved.pending or identity not in saved.member_ids:
                continue
            if (saved.member_ids[0], saved.destination) == (identity, request):
                return saved
            raise _profile_conflict(saved, "profile change pending")
        if after == before or isinstance(destination, ProfileRename) and after.name == before.name:
            rows[:] = proposed
            return after
        if operation and frozenset(member_ids[1:]) != frozenset(expected_children):
            raise StaffRefused(f"{identity}: the saved director set changed: {', '.join(member_ids[1:])}")
        try:
            _validate(proposed)
        except StaffRefused as error:
            raise StaffRefused(f"{error}: {', '.join(member_ids)}") from error
        _require_unclaimed_worktrees(proposed, original, _cleanup)
        _require_unreserved_identities(proposed, _cleanup)
        members = _profile_member_changes(original, desired, member_ids)
        if all(member.old_keys == member.new_keys for member in members):
            rows[:] = proposed
            return after
        registry = _profile_registry()
        path = registry.registry_path().expanduser().resolve()
        text = registry.registry_text(path)
        profiles = _registry_profile_changes(text, members, original, desired)
        if all(row.before == row.after for row in profiles):
            rows[:] = proposed
            return after
        receipt = ProfileOperationReceipt(attempt_id, request, members, parents,
                                          _profile_staff_revision(rows), path,
                                          hashlib.sha256(text.encode()).hexdigest(), profiles,
                                          approved_rename=approved_rename)
        if pending_profile_owner(tuple(receipt.keys), identity):
            raise _profile_conflict(receipt, "profile change pending")
        _save_profile_receipt(receipt)
        return receipt

    result = _staff_transaction(lambda rows, pending, cleanup, _proofs: prepare(rows, pending, cleanup),
                                publication=publication, check_profile_fence=lambda: not legacy,
                                publication_ready=lambda result: isinstance(result, StaffRow))
    return _recover_profile_operation(result, publication) if isinstance(result, ProfileOperationReceipt) else result


def _find_profile_rename(old: str, new: str, *, recover: bool) -> StaffRow | None:
    if not is_owner():
        result = _remote(["profile-operation", "recover-rename" if recover else "pending-rename"],
                         input_text=json.dumps([old, new]))
        return None if result is None else StaffRow.from_json(result)
    matches = [receipt for receipt in _profile_receipts()
               if receipt.destination == ProfileRename(new) and receipt.pending
               and old in (receipt.members[0].before.name, receipt.member_ids[0], *_profile_aliases(receipt))]
    if len(matches) > 1:
        raise StaffRefused(f"multiple pending renames for {old}")
    if not matches:
        return None
    receipt = matches[0]
    if recover:
        _ = _recover_profile_operation(receipt)
    return receipt.members[0].before


def pending_profile_rename(old: str, new: str) -> StaffRow | None:
    """Return the original row if the rename still holds its profile."""
    return _find_profile_rename(old, new, recover=False)


def recover_profile_rename(old: str, new: str) -> StaffRow | None:
    """Complete the pending rename and return its original row."""
    return _find_profile_rename(old, new, recover=True)


@dataclass(frozen=True)
class TransferProfileRecovery:
    member: StaffRow
    operation: str
    notice: ProfileNoticeState

    def encode(self) -> dict[str, object]:
        return {"member": self.member.to_json(), "operation": self.operation, "notice": self.notice}

    @classmethod
    def decode(cls, value: object) -> TransferProfileRecovery:
        fields = cast(dict[str, object], value)
        return cls(StaffRow.from_json(fields["member"]), str(fields["operation"]),
                   ProfileNoticeState(str(fields["notice"])))


def recover_profile_transfer(giving: StaffId, unit: str, receiving: StaffId) -> TransferProfileRecovery | None:
    """Recover a transfer by the parent IDs and the original unit selector."""
    if not is_owner():
        result = _remote(["profile-operation", "recover-transfer"], input_text=json.dumps([giving, unit, receiving]))
        return None if result is None else TransferProfileRecovery.decode(result)
    record = authority_snapshot()
    source, target = record.by_id(giving), record.by_id(receiving)
    if (source is None or target is None or base_kind(source.kind) != "showrunner"
            or source.kind != target.kind):
        return None
    matches: list[ProfileOperationReceipt] = []
    for receipt in _profile_receipts():
        original = receipt.members[0].before
        if (receipt.destination != ProfileMove(ReportsTo(receiving)) or isinstance(receipt.stage, ProfileRejected)
                or receipt.notice == ProfileNoticeState.PLACED or original.parent != ReportsTo(giving)
                or base_kind(original.kind) != "unit" or unit not in (original.id, *original.current_and_former_names)):
            continue
        if isinstance(receipt.stage, ProfileComplete) and not _profile_state(record.all_rows, receipt, after=True):
            continue
        member = record.by_id(original.id)
        if member is not None and is_test_kind(member.kind) == is_test_kind(source.kind):
            matches.append(receipt)
    if not matches:
        return None
    receipt = max(matches, key=lambda item: _profile_receipt_path(item.identity).stat().st_mtime_ns)
    return TransferProfileRecovery(_recover_profile_operation(receipt), receipt.identity, receipt.notice)


def record_profile_transfer_delivery(operation: str, state: ProfileNoticeState) -> None:
    """Record transfer notice acceptance or placement."""
    if not is_owner():
        _ = _remote(["profile-operation", "transfer-delivery"], input_text=json.dumps([operation, state]))
        return

    def edit(rows: list[StaffRow], _pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
        receipt = _read_profile_receipt(_profile_receipt_path(operation))
        order = tuple(ProfileNoticeState)
        current, desired = order.index(receipt.notice), order.index(state)
        if (not isinstance(receipt.destination, ProfileMove) or not isinstance(receipt.stage, ProfileComplete)
                or desired > current + 1):
            raise _profile_conflict(receipt, "invalid transfer notice step")
        _require_profile_state(rows, receipt, after=True)
        if desired > current:
            _save_profile_receipt(replace(receipt, notice=state))

    _record_transaction(edit, report_unchanged=False)


def test_director_group(record: StaffSnapshot, source: StaffRow, parent: StaffId,
                        children: Sequence[StaffId]) -> bool:
    """Check that the director and every affected member belong to development."""
    return is_test_kind(source.kind) and all(
        (row := record.by_id(identity)) is not None and is_test_kind(row.kind) for identity in (source.id, parent, *children))


def live_director_profile(record: StaffSnapshot, source: StaffRow, parent: StaffId,
                          children: Sequence[StaffId]) -> bool:
    """Only a live group with a named profile needs a profile operation."""
    directors = (source, *(row for row in record.rows if row.id in children))
    return (not is_test_kind(source.kind)
            and all((row := record.by_id(identity)) is not None and not is_test_kind(row.kind)
                    for identity in (parent, *children))
            and has_director_profile(record, directors))


def restore_profile_directors(operation: str, source: StaffRow, children: tuple[StaffId, ...], *,
                              validate_only: bool = False) -> StaffRow:
    """Validate or restore the saved director group and its saved profile rows."""
    if not is_owner():
        response = _remote(["profile-operation", "restore-directors"],
                           input_text=json.dumps([operation, source.to_json(), children, validate_only]))
        return StaffRow.from_json(response)
    inverse_id = hashlib.sha256(f"restore:{operation}:{source.id}".encode()).hexdigest()[:32]

    def prepare(rows: list[StaffRow], _pending: set[StaffId],
                cleanup: dict[StaffId, RetirementCleanupReceipt]) -> ProfileOperationReceipt | StaffRow:
        record = StaffSnapshot(tuple(rows))
        if not isinstance(source.parent, ReportsTo) or not all(
                (row := record.by_id(identity)) is not None and is_test_kind(row.kind) == is_test_kind(source.kind)
                for identity in (source.id, source.parent.id, *children)):
            raise StaffRefused(f"{source.id}: the journal has no proven director group")
        saved_group = source.id, frozenset(children)
        inverse = _profile_attempt(
            inverse_id, lambda saved: saved.destination == ProfileRestore(operation)
            and (saved.member_ids[0], frozenset(saved.member_ids[1:])) == saved_group)
        if isinstance(inverse, ProfileOperationReceipt):
            _validate_profile_restore(record, inverse, cleanup)
            return source if validate_only else inverse

        forward = _profile_attempt(
            operation, lambda saved: isinstance(saved.destination, ProfileConversion)
            and (saved.member_ids[0], frozenset(saved.member_ids[1:])) == saved_group) if operation else None
        if isinstance(forward, ProfileOperationReceipt):
            before = forward.members[0].before
            origin = replace(source, parent=STAFF_ROOT) if isinstance(before.parent, StaffRoot) else source
            if (not isinstance(forward.stage, ProfileComplete)
                    or _profile_staff_fields(before) != _profile_staff_fields(origin)
                    or forward.members[0].after.parent != source.parent):
                raise _profile_conflict(forward, "the saved demotion group differs from its receipt")
            _require_profile_state(rows, forward, after=True)
            if not _profile_registry().matches_profile_ownership(forward.registry, forward.profiles, after=True):
                raise _profile_conflict(forward, "registry changed after conversion")
            main = replace(forward.members[0].reverse(), after=source)
            receipt = ProfileOperationReceipt(inverse.identity, ProfileRestore(operation),
                                              (main, *(member.reverse() for member in forward.members[1:])), forward.parents,
                                              _profile_staff_revision(rows), forward.registry, forward.stage.publication.revision,
                                              tuple(row.reverse() for row in forward.profiles))
            _validate_profile_restore(record, receipt, cleanup)
            if pending_profile_owner(tuple(receipt.keys), source.id):
                raise _profile_conflict(receipt, "profile change pending")
            if not validate_only:
                _save_profile_receipt(receipt)
        else:
            desired, restored = _plan_legacy_test_restore(record, source, children)
            _validate(list(desired.all_rows))
            _require_unclaimed_worktrees(list(desired.all_rows), record, cleanup)
            _require_unreserved_identities(list(desired.all_rows), cleanup)
            _require_unfenced_staff(rows, desired.all_rows, "")
            if not validate_only:
                rows[:] = list(desired.all_rows)
            return restored
        return source if validate_only else receipt

    result = _record_transaction(prepare, report_unchanged=False)
    return _recover_profile_operation(result) if isinstance(result, ProfileOperationReceipt) else result


def _validate_profile_restore(record: StaffSnapshot, receipt: ProfileOperationReceipt,
                              cleanup: Mapping[StaffId, RetirementCleanupReceipt]) -> None:
    restored = _profile_state(record.all_rows, receipt, after=True)
    published = _profile_registry().matches_profile_ownership(receipt.registry, receipt.profiles, after=True)
    if not published and (not isinstance(receipt.stage, ProfilePrepared) or not
                          _profile_registry().matches_profile_ownership(receipt.registry, receipt.profiles, after=False)):
        raise _profile_conflict(receipt, "registry changed during profile restore")
    if restored and published:
        return
    if isinstance(receipt.stage, ProfileComplete):
        raise _profile_conflict(receipt, "staff changed after profile restore")
    _require_profile_state(record.all_rows, receipt, after=False)
    desired = _profile_staff_after(record.all_rows, receipt)
    _validate(desired)
    _require_unclaimed_worktrees(desired, record, cleanup)
    _require_unreserved_identities(desired, cleanup)
    _require_unfenced_staff(record.all_rows, desired, receipt.identity)


def _plan_legacy_test_restore(original: StaffSnapshot, source: StaffRow,
                              children: tuple[StaffId, ...]) -> tuple[StaffSnapshot, StaffRow]:
    from scripts.lib import registry_rows

    head = _required(list(original.all_rows), source.id)
    if (_profile_staff_fields(head) == _profile_staff_fields(source)
            and _profile_children(original.rows, source.id) == frozenset(children)):
        return original, head
    ids = (source.id, *children)
    if (base_kind(head.kind) != "unit" or head.name != source.name or head.parent != source.parent
            or _profile_children(original.rows, source.id)
            or any((child := original.by_id(identity)) is None or base_kind(child.kind) not in ("unit", "showrunner")
                   or child.parent != source.parent for identity in children)):
        raise StaffRefused(f"legacy demotion ownership changed: {', '.join(ids)}")
    restored = replace(head, kind=source.kind, worktree=source.worktree, doc=source.doc,
                       showrunner_log=source.showrunner_log, unit_type=source.unit_type)
    desired = StaffSnapshot(tuple(restored if row.id == source.id else replace(row, parent=ReportsTo(source.id))
                                  if row.id in children else row for row in original.all_rows))
    values = registry_rows.role_values(_profile_registry().registry_text())
    for member in _profile_member_changes(original, desired, ids):
        keys = set(member.old_keys).symmetric_difference(member.new_keys)
        if any(("roles", setting) in values for key in keys for setting in registry_rows.parse_role_key(key).settings()):
            raise StaffRefused(f"legacy journal cannot prove the ownership of the profile rows for {', '.join(ids)}")
    return desired, restored


def change_director(identity: StaffId, destination: ShowrunnerRole | UnitRole, *,
                    previous: PresentWorktree | WorktreeUnfilled = WORKTREE_UNFILLED,
                    prepare: Callable[[], object] | None = None,
                    profile_operation: str = "", profile_children: tuple[StaffId, ...] = ()) -> StaffRow:
    """Change a director's role and preserve its identity and workers."""
    validate_unit_name_for_write(destination.name)
    promoting = isinstance(destination, ShowrunnerRole)
    location = destination.doc if isinstance(destination, ShowrunnerRole) else destination.worktree
    arguments = ["promote-unit" if promoting else "demote-showrunner", identity,
                 "--name", destination.name, "--parent", destination.parent,
                 "--machine", location.machine, "--path", str(location.path)]
    if isinstance(destination, UnitRole):
        arguments.extend(("--unit-type", destination.unit_type))
        if profile_operation:
            arguments.extend((f"--profile-id={profile_operation}", f"--profile-children={','.join(profile_children)}"))
    elif isinstance(destination.log, ShowrunnerLog):
        arguments.append(f"--showrunner-log={destination.log.path.as_posix()}")
    record = initial_snapshot()
    current = record.by_id(identity)
    if isinstance(previous, WorktreeUnfilled) and current is not None and isinstance(current.worktree, PresentWorktree):
        previous = current.worktree
    peer = _peer_staff_publication.get()
    if promoting and isinstance(previous, WorktreeUnfilled) and isinstance(peer, PeerStaffPublication):
        previous = PresentWorktree(peer.machine, peer.locations[-1])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        source = "unit" if promoting else "showrunner"
        kind = staff_kind("showrunner" if promoting else "unit", test=is_test_kind(row.kind))
        doc = (_document_for_owner(rows, row.id, destination.doc)
               if isinstance(destination, ShowrunnerRole) else DOC_UNFILLED)
        log = SHOWRUNNER_LOG_UNFILLED
        if isinstance(destination, ShowrunnerRole):
            log = destination.log if isinstance(destination.log, ShowrunnerLog) else row.showrunner_log
        changed = replace(row, kind=kind, name=destination.name, parent=ReportsTo(destination.parent),
                          unit_type=NotUnit() if promoting else UnitDetails(cast(UnitRole, destination).unit_type),
                          worktree=WORKTREE_UNFILLED if promoting else cast(UnitRole, destination).worktree,
                          doc=doc, showrunner_log=log)
        if row.kind == kind:
            if row != changed:
                raise StaffRefused(f"{identity}: director destination conflicts")
            return row
        if promoting and isinstance(previous, PresentWorktree) and row.worktree != previous:
            raise StaffRefused(f"{identity}: worktree changed before the role change")
        if base_kind(row.kind) != source:
            raise StaffRefused(f"{identity}: role change requires a {source}")
        if not promoting or destination.name != row.name:
            require_available_name(destination.name, (other for other in rows if other.id != row.id))
        _require_document_change(row, doc)
        rows[rows.index(row)] = changed
        if not promoting:
            # A unit cannot own other directors. Its workers retain their parent.
            rows[:] = [replace(child, parent=changed.parent)
                       if child.parent == ReportsTo(identity) and base_kind(child.kind) in {"unit", "showrunner"}
                       else child for child in rows]
        return changed

    def convert_profile(publication: StaffPublication | OrdinaryStaffWrite = ORDINARY_STAFF_WRITE) -> StaffRow:
        return _profile_edit(identity, ProfileConversion(destination), edit, operation=profile_operation,
                             expected_children=profile_children, publication=publication)

    local_write = None
    if current is not None:
        children = tuple(row.id for row in record.rows if not promoting and row.reports_to(identity)
                         and base_kind(row.kind) in ("unit", "showrunner"))
        if is_test_kind(current.kind) or profile_operation or live_director_profile(record, current, destination.parent, children):
            local_write = convert_profile
    if isinstance(destination, UnitRole):
        return _publish_staff_location(arguments, destination.worktree, edit, previous=previous, prepare=prepare,
                                       local_write=local_write)
    if isinstance(previous, PresentWorktree):
        return _publish_staff_location(arguments, previous, edit, prepare=prepare if local_write else None,
                                       local_write=local_write)
    if not is_owner():
        return _remote_row(arguments)
    return convert_profile() if local_write else _transaction(edit)


def promote_unit(identity: StaffId, *, name: str, parent: StaffId, doc: LiveDoc,
                 showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED,
                 previous: PresentWorktree | WorktreeUnfilled = WORKTREE_UNFILLED) -> StaffRow:
    """Promote the same session through the shared director writer."""
    return change_director(identity, ShowrunnerRole(name, parent, doc, showrunner_log), previous=previous)


def publish_native_ids(expected: StaffSnapshot, identities: Mapping[StaffId, StaffId],
                       additions: tuple[StaffRow, ...] = ()) -> StaffSnapshot:
    """Finish a migration in the single staff writer after its references are ready."""
    def edit(rows: list[StaffRow], pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> StaffSnapshot:
        if tuple(rows) != expected.all_rows:
            raise StaffRefused("staff changed during migration; read a fresh snapshot")
        for old, identity in identities.items():
            _ = native_id(identity)
            if not old.startswith("s") and old != identity:
                raise StaffRefused(f"{old}: a native staff id is fixed")
        changed = [replace(row, id=identities.get(row.id, row.id),
                           current_session=(identities.get(row.id, row.current_session)
                                            if row.id.startswith("s") else row.current_session),
                           parent=ReportsTo(identities.get(row.parent.id, row.parent.id)) if isinstance(row.parent, ReportsTo) else StaffRoot())
                   for row in rows]
        for row in additions:
            _ = native_id(row.id)
            existing = _row_by_id(changed, row.id)
            if existing is not None and existing != row:
                raise StaffRefused(f"{row.id}: migration destination conflicts")
            if existing is None:
                if (isinstance(row.worktree, (PresentWorktree, RemovedWorktree))
                        or isinstance(row.launch_folder, SessionLaunchFolder)):
                    raise StaffRefused(f"{row.id}: migration cannot add a protected location")
                changed.append(row)
        rows[:] = changed
        retired = {identities.get(identity, identity) for identity in pending}
        pending.clear()
        pending.update(retired)
        return StaffSnapshot(tuple(sorted(rows, key=lambda row: row.id)),
                             tuple(sorted(pending)))
    return _record_transaction(edit)


LIST_KEEPER_KEY = "page.list.owner"
_LIST_KEEPER_CHECK = "~/.claude/scripts/lib/py ~/.claude/scripts/lib/conf.py get console page.list.owner"


def row_check(staff_id: StaffId) -> str:
    """The command that shows one staff row, for a refusal text."""
    return f"~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py get {staff_id}"


class ListKeeperUnset(StaffRefused):
    """page.list.owner in config/console.conf gives no List producer staff ID."""

    def __init__(self, cause: str) -> None:
        super().__init__(f"{LIST_KEEPER_KEY} in config/console.conf gives no List producer staff ID: {cause}. "
                         + f"Check it with: {_LIST_KEEPER_CHECK}")


def list_keeper_id(settings: conf.ConfigRead | None = None) -> StaffId:
    """The fixed staff ID of the List producer: page.list.owner in config/console.conf (List 2946).

    This is the one reader of the key. Raise ListKeeperUnset when the key has no usable staff ID.
    """
    try:
        configured = (conf.read_or_repository("console") if settings is None else settings).origin(LIST_KEEPER_KEY, str)
    except (OSError, ValueError) as error:
        raise ListKeeperUnset(str(error)) from error
    if isinstance(configured, conf.UnavailableValue):
        raise ListKeeperUnset(configured.reason)
    if not configured.value.strip():
        raise ListKeeperUnset("the value is empty")
    if not _valid_id(configured.value):
        raise ListKeeperUnset(f"{configured.value!r} is not a staff ID")
    return StaffId(configured.value)


def require_list_producer_id(rows: Iterable[StaffRow], action: str) -> StaffId:
    """Give the List producer ID before a producer is renamed or retired (List 3016).

    Refuse when page.list.owner gives no staff ID of a producer row: the change could then remove the List producer.
    """
    try:
        keeper = list_keeper_id()
    except ListKeeperUnset as error:
        raise StaffRefused(f"No producer can be {action}: {error}") from error
    if not any(row.id == keeper and base_kind(row.kind) == "producer" for row in rows):
        raise StaffRefused(f"No producer can be {action}: {LIST_KEEPER_KEY} is {keeper}, and no producer row has this ID. "
                           + f"Check the row with: {row_check(keeper)}")
    return keeper


# A rename keeps the old name of these kinds, so a send to the old name can name the new one.
FORMER_NAME_KINDS = frozenset(("unit", "producer", "showrunner"))


def rename(staff_id: StaffId, new_name: str, *,
           showrunner_log: ShowrunnerLog | ShowrunnerLogUnfilled = SHOWRUNNER_LOG_UNFILLED) -> StaffRow:
    if not is_owner():
        arguments = ["rename", staff_id, f"--name={new_name}"]
        if isinstance(showrunner_log, ShowrunnerLog):
            arguments.append(f"--showrunner-log={showrunner_log.path.as_posix()}")
        renamed = _remote_row(arguments)
    else:
        def edit(rows: list[StaffRow]) -> StaffRow:
            row = _required(rows, staff_id)
            if isinstance(showrunner_log, ShowrunnerLog) and base_kind(row.kind) != "showrunner":
                raise StaffRefused(f"{row.kind} cannot hold showrunner_log")
            others = tuple(other for other in rows if other.id != row.id)
            former_names = row.former_names
            if new_name != row.name and base_kind(row.kind) != "producer":
                require_available_name(new_name, others)
            if base_kind(row.kind) in FORMER_NAME_KINDS and new_name != row.name and row.name not in former_names:
                former_names = (*former_names, row.name)
            if base_kind(row.kind) == "unit":
                validate_unit_name_for_write(new_name)
            elif base_kind(row.kind) == "producer":
                validate_name(row.kind, new_name)
                if row.id == require_list_producer_id(rows, "renamed") or row.awaits_legacy_removal:
                    raise StaffRefused(f"{row.name}: this producer cannot be renamed")
                _require_available_current_name(new_name, others)
                require_available_name(new_name, others)
            renamed = replace(row, name=new_name, former_names=former_names, showrunner_log=showrunner_log
                              if isinstance(showrunner_log, ShowrunnerLog) else row.showrunner_log)
            rows[rows.index(row)] = renamed
            return renamed

        renamed = _profile_edit(staff_id, ProfileRename(new_name), edit)
    if base_kind(renamed.kind) == "worker":
        herdr = import_module("scripts.herdr.herdr")
        herdr_types = import_module("scripts.herdr.herdr_types")
        client = cast(Callable[[str], object], herdr.Herdr)
        shared_session = cast(Callable[[], str], herdr.shared_session)
        display_failure = cast(type[Exception], herdr_types.HerdrFailure)

        try:
            retitle = cast(Callable[[str], bool], getattr(client(shared_session()), "retitle_row"))
            _ = retitle(renamed.id)
        except (OSError, ValueError, display_failure) as error:
            print(f"anomaly: worker display: {error}", file=sys.stderr)
    return renamed


def _add_former_name(staff_id: StaffId, name: str) -> StaffRow:
    if not is_owner():
        return _remote_row(["add-former-name", staff_id, f"--name={name}"])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, staff_id)
        if base_kind(row.kind) not in FORMER_NAME_KINDS:
            raise StaffRefused(f"{row.name}: adding a former name requires a unit, producer or showrunner")
        validate_name(row.kind, name)
        others = tuple(other for other in rows if other.id != row.id)
        _require_available_current_name(name, others)
        require_available_name(name, others)
        if name in row.current_and_former_names:
            return row
        changed = replace(row, former_names=(name, *row.former_names))
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def move(staff_id: StaffId, new_parent: ReportsTo | StaffRoot) -> StaffRow:
    if not is_owner():
        return _remote_row(["move", staff_id, f"--parent={new_parent.id if isinstance(new_parent, ReportsTo) else 'none'}"])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, staff_id)
        moved = replace(row, parent=new_parent)
        rows[rows.index(row)] = moved
        return moved

    return _profile_edit(staff_id, ProfileMove(new_parent), edit)


class HoldWrite(StrEnum):
    GUARDED = "guarded"
    OWNER = "owner"
    PRESERVE_MESSAGES = "preserve-messages"


class _PauseFiles(Protocol):
    @property
    def path(self) -> Path: ...
    @property
    def sealed_path(self) -> Path: ...
    def restore_legacy(self) -> None: ...
    def reopen(self) -> None: ...
    def discard_accepted(self) -> None: ...
    def delivery_complete(self, directory: Path) -> bool: ...


class _PauseStorage(Protocol):
    def request_unread_delivery(self, identity: StaffId, previous: StaffId, host: str = "",
                                restarted: str = "") -> None: ...
    PauseFiles: Callable[[StaffId, str], _PauseFiles]
    def pause_lock(self, identity: StaffId) -> AbstractContextManager[None]: ...
    def message_state_directory(self) -> Path: ...


def _pause_storage() -> _PauseStorage:
    return cast(_PauseStorage, cast(object, import_module("scripts.message.review_hold")))


def is_paused_or_exited(row: StaffRow) -> bool:
    return isinstance(row.paused, Paused) or isinstance(row.exited, Exited)


def must_stay_stopped(row: StaffRow) -> bool:
    """Tell if an account move or a task must not start this worker. A document worker uses its own move."""
    return base_kind(row.kind) == "worker" and is_paused_or_exited(row) and not row.is_document_worker


def command_reference(row: StaffRow) -> str:
    """Give the word that names a member in a command. Workers of different directors can have the same name."""
    return row.id if base_kind(row.kind) == "worker" else row.name


def stay_stopped_reason(row: StaffRow, *, live: bool | None = None) -> str:
    """Name the pause or the exit of a worker and the command that ends it.

    `live` tells if the session runs. With None, the text does not name the session."""
    state = "is paused" if isinstance(row.paused, Paused) else "exited"
    session = "" if live is None else ", but its session runs" if live else " and stays stopped"
    return f"The worker {state}{session}. Run `agents resume {command_reference(row)}`"


def _hold_row(rows: Sequence[StaffRow], reference: str) -> StaffRow:
    row = _lookup(rows, reference)
    if row is None:
        matches = [member for member in rows if base_kind(member.kind) == "unit" and member.name == reference]
        row = matches[0] if len(matches) == 1 else None
    if row is None:
        raise StaffNotFound(StaffId(reference))
    return row


def _guard_hold_write(reference: str, command: list[str], write: Callable[[StaffRow], StaffRow]) -> StaffRow:
    """Run the state change under the lock on the receiving machine."""
    from scripts.agents import remote

    row = _hold_row(initial_snapshot().rows, reference)
    if base_kind(row.kind) not in PAUSE_MESSAGE_KINDS:
        return write(row)
    host = member_machine(row)
    if host and not _file_override():
        location = remote.machine_alias(host)
        if isinstance(location, remote.MachineNameRefused):
            raise StaffRefused(location.reason)
        if location.alias != remote.this_machine():
            verb, _, *options = command
            return StaffRow.from_json(_remote([verb, row.id, *options], machine=location.alias))
    with _pause_storage().pause_lock(row.id):
        current = authority_snapshot().by_id(row.id)
        if current is None:
            raise StaffNotFound(row.id)
        if member_machine(current) != host:
            raise StaffRefused(f"{current.name}: the receiving machine changed")
        return write(current)


def _hold_write_command(reference: str, hold: Paused | Exited | Active) -> list[str]:
    state = "paused" if isinstance(hold, Paused) else "exited" if isinstance(hold, Exited) else "active"
    return ["set-hold", reference, "--state", state,
            "--record", json.dumps(hold.to_json() if isinstance(hold, HoldRecord) else {})]


def set_hold(reference: str, hold: Paused | Exited | Active) -> StaffRow:
    """Write a lifecycle state while the receiver excludes deliveries."""
    def write(row: StaffRow) -> StaffRow:
        mode = HoldWrite.OWNER
        if base_kind(row.kind) in PAUSE_MESSAGE_KINDS:
            if isinstance(hold, (Active, Exited)) and isinstance(row.paused, Paused):
                saved = _pause_storage().PauseFiles(row.id, row.paused.resume_key(row.id))
                saved.restore_legacy()
                if saved.path.exists():
                    mode = HoldWrite.PRESERVE_MESSAGES
            if isinstance(hold, Paused) and isinstance(row.paused, Active) and isinstance(row.resume_pending, ResumePending):
                storage = _pause_storage()
                key = row.resume_pending.key
                saved = storage.PauseFiles(row.id, key)
                if saved.delivery_complete(storage.message_state_directory()):
                    saved.discard_accepted()
                elif saved.sealed_path.exists():
                    mode = HoldWrite.PRESERVE_MESSAGES
                else:
                    saved.restore_legacy()
        return _write_hold(str(row.id), hold, mode)

    return _guard_hold_write(reference, _hold_write_command(reference, hold), write)


def _write_hold(reference: str, hold: Paused | Exited | Active, mode: HoldWrite) -> StaffRow:
    if not is_owner():
        return _remote_row([*_hold_write_command(reference, hold), f"--hold-write={mode}"])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _hold_row(rows, reference)
        pending = row.resume_pending
        if isinstance(hold, Paused):
            paused = row.paused
            if isinstance(paused, Paused):
                if paused.keep_workers and not hold.keep_workers:
                    paused = replace(paused, keep_workers=False)
                changed = replace(row, paused=paused, exited=Active())
            else:
                pending = row.resume_pending if mode is HoldWrite.PRESERVE_MESSAGES else NoPendingResume()
                changed = replace(row, paused=hold, exited=Active(), resume_pending=pending)
        else:
            if mode is HoldWrite.PRESERVE_MESSAGES and isinstance(row.paused, Paused) and isinstance(pending, NoPendingResume):
                pending = ResumePending(row.paused.resume_key(row.id), row.paused)
            exited = (row.exited if isinstance(row.exited, Exited) else hold) if isinstance(hold, Exited) else Active()
            changed = replace(row, paused=Active(), exited=exited, resume_pending=pending)
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def _hold(reference: str, why: str, state: type[Paused] | type[Exited], *, keep_workers: bool = False) -> StaffRow:
    from scripts.lib.user_zone import user_zone

    caller = by_current_session(runtime_id())
    since = datetime.now(user_zone()).isoformat()
    name = caller.name if caller else ""
    hold = Paused(since, name, why, keep_workers=keep_workers) if state is Paused else Exited(since, name, why)
    return set_hold(reference, hold)


def pause(reference: str, why: str, *, keep_workers: bool = False) -> StaffRow:
    """Record the director's pause request."""
    return _hold(reference, why, Paused, keep_workers=keep_workers)


def exit(reference: str, why: str) -> StaffRow:
    """Record the director's exit request."""
    return _hold(reference, why, Exited)


def session_started_at(start: str) -> datetime:
    """Convert the OS start identity to the time used by exit records."""
    if sys.platform == "darwin":
        return datetime.strptime(start, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    since_boot = int(start) / os.sysconf("SC_CLK_TCK")
    boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    return datetime.fromtimestamp(boot + since_boot, timezone.utc)


def _record_session_start(identity: StaffId, session: StaffId, started_at: datetime,
                          producer_start: NativeOwnerStart | UnprovedNativeStart = UNPROVED_NATIVE_START) -> None:
    if not is_owner():
        _ = _remote(["record-start", identity, session, started_at.isoformat(),
                     *(["--producer-start", producer_start.encode()] if isinstance(producer_start, NativeOwnerStart) else [])])
        return

    def edit(rows: list[StaffRow]) -> None:
        row = _row_by_id(rows, identity)
        if row is None or row.current_session != session:
            return
        started = row
        if base_kind(row.kind) == "producer" and isinstance(producer_start, NativeOwnerStart):
            started = _with_owner_receipt(row, producer_start.family, producer_start.host, producer_start.started_at)
        if isinstance(row.exited, Exited):
            with suppress(ValueError):
                since = datetime.fromisoformat(row.exited.since)
                if since.tzinfo is not None and started_at > since:
                    started = replace(started, exited=Active())
        rows[rows.index(row)] = started

    _record_transaction(lambda rows, pending, cleanup: edit(rows), report_unchanged=False)


def record_start(proof: ProvedSessionStart) -> None:
    """Record a proved producer start or clear an exit that precedes the start."""
    from scripts.message import session_records as sessions

    with slot_operation(proof.staff_id, str(proof.staff_id)):
        process = proof.process_generation
        if process.start and sessions.process_start(process.pid) == process.start:
            started_at = session_started_at(process.start)
            if proof.producer_family == "unproved":
                _record_session_start(proof.staff_id, proof.native_id, started_at)
                return

            from scripts.agents import remote

            row = local_snapshot().by_id(proof.staff_id)
            producer_start = UNPROVED_NATIVE_START
            if row is not None and base_kind(row.kind) == "producer" and is_test_kind(row.kind):
                producer_start = _producer_start(proof.native_id, process=process)
                if isinstance(producer_start, UnprovedNativeStart) or producer_start.family != proof.producer_family:
                    # Use whole seconds for repeat hooks from this process.
                    date = started_at.replace(microsecond=0)
                    producer_start = NativeOwnerStart(proof.producer_family, remote.local_machine(), date)
                if (isinstance(row.exited, Active)
                        and OwnerReceipt(row.id, proof.native_id, producer_start.family,
                                         producer_start.host, producer_start.started_at) in row.owner_receipts):
                    return
            _record_session_start(proof.staff_id, proof.native_id, started_at, producer_start)


def resume(reference: str) -> StaffRow:
    """Remove the pause or exit record."""
    return set_hold(reference, Active())


def begin_resume(identity: StaffId, pause: Paused) -> StaffRow:
    """Save the continuation and clear the matching pause in one write."""
    command = ["begin-resume", identity, "--record", json.dumps(pause.to_json())]
    return _guard_hold_write(identity, command, lambda row: _write_begin_resume(row.id, pause))


def _write_begin_resume(identity: StaffId, pause: Paused) -> StaffRow:
    if not is_owner():
        return _remote_row(["begin-resume", identity, "--record", json.dumps(pause.to_json()), "--hold-write=owner"])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if isinstance(row.resume_pending, ResumePending) and isinstance(row.paused, Active):
            return row
        if row.paused != pause or isinstance(row.exited, Exited):
            raise StaffRefused(f"{row.name}: the pause changed")
        pending = (replace(row.resume_pending, original_pause=pause) if isinstance(row.resume_pending, ResumePending)
                   else ResumePending(pause.resume_key(identity), pause))
        changed = replace(row, paused=Active(), resume_pending=pending)
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def finish_resume(identity: StaffId, key: str, *, restore_pause: bool = False) -> StaffRow:
    """Settle the matching continuation and preserve any newer hold."""
    def write(row: StaffRow) -> StaffRow:
        if isinstance(row.paused, Paused) or isinstance(row.exited, Exited):
            return row
        if isinstance(row.resume_pending, ResumePending) and row.resume_pending.key == key:
            saved = _pause_storage().PauseFiles(row.id, key)
            if restore_pause:
                saved.reopen()
            else:
                saved.discard_accepted()
        return _write_finish_resume(identity, key, restore_pause=restore_pause)

    command = ["finish-resume", identity, f"--resume-key={key}", *(["--restore-pause"] if restore_pause else [])]
    return _guard_hold_write(identity, command, write)


def _write_finish_resume(identity: StaffId, key: str, *, restore_pause: bool) -> StaffRow:
    if not is_owner():
        return _remote_row(["finish-resume", identity, f"--resume-key={key}", "--hold-write=owner",
                            *(["--restore-pause"] if restore_pause else [])])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        pending = row.resume_pending
        if isinstance(pending, NoPendingResume) or pending.key != key:
            return row
        pause = row.paused
        if restore_pause and isinstance(pause, Active) and isinstance(row.exited, Active):
            pause = pending.original_pause
        changed = replace(row, paused=pause, resume_pending=NoPendingResume())
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def set_worktree(unit: StaffId, worktree: PresentWorktree | RemovedWorktree, *,
                 expected: PresentWorktree | RemovedWorktree | WorktreeUnfilled,
                 unit_process: UnitProcess | None = None) -> StaffRow:
    """Set one unit's worktree through the existing owner transaction."""
    previous = (["--expected-state", "unfilled"] if isinstance(expected, WorktreeUnfilled) else
                ["--expected-state", "present" if isinstance(expected, PresentWorktree) else "removed",
                 "--expected-machine", expected.machine, "--expected-path", str(expected.path)])
    branch = (["--branch", worktree.branch.value]
              if isinstance(worktree, RemovedWorktree) and isinstance(worktree.branch, ParkedBranch) else [])
    if isinstance(expected, RemovedWorktree) and isinstance(expected.branch, ParkedBranch):
        previous.extend(("--expected-branch", expected.branch.value))
    command = ["set-worktree", unit, "--machine", worktree.machine, "--path", str(worktree.path),
               "--state", "present" if isinstance(worktree, PresentWorktree) else "removed", *branch, *previous]
    observed = None
    if unit_process is not None:
        if not isinstance(worktree, PresentWorktree):
            raise StaffRefused("unit process proof requires a present worktree")
        command.extend(("--unit-process", unit_process.encode()))
        if is_owner():
            observed = _required(local_snapshot().all_rows, unit)
            if observed.kind not in ("unit", "test_unit"):
                raise StaffRefused("unit process proof requires a unit")

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, unit)
        if observed is not None:
            _check_unit_owner(row, observed)
        if base_kind(row.kind) not in ("unit", "producer"):
            raise StaffRefused("set-worktree requires a unit or producer")
        if row.worktree == worktree:
            return row
        if row.worktree != expected:
            raise StaffRefused(f"{unit}: worktree differs from the expected value {expected!r}; found {row.worktree!r}")
        changed = replace(row, worktree=_keep_location_fields(worktree, row.worktree))
        rows[rows.index(row)] = changed
        return changed

    return _publish_staff_location(command, worktree, edit, previous=expected, unit_process=unit_process)


def set_code_mode(identity: StaffId) -> StaffRow:
    """Mark a unit or showrunner to launch in Code Mode."""
    if not is_owner():
        return _remote_row(["set-code-mode", identity])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if base_kind(row.kind) not in {"unit", "showrunner"}:
            raise StaffRefused("set-code-mode requires a unit or showrunner")
        if isinstance(row.code_mode, CodeMode):
            return row
        changed = replace(row, code_mode=CodeMode())
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def clear_code_mode(identity: StaffId) -> StaffRow:
    """Remove the Code Mode mark from a unit or showrunner."""
    if not is_owner():
        return _remote_row(["clear-code-mode", identity])

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if base_kind(row.kind) not in {"unit", "showrunner"}:
            raise StaffRefused("clear-code-mode requires a unit or showrunner")
        if isinstance(row.code_mode, NoCodeMode):
            return row
        changed = replace(row, code_mode=NoCodeMode())
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


@dataclass(frozen=True)
class NoExpectedDocument:
    """The caller did not supply a prior binding."""


NO_EXPECTED_DOCUMENT = NoExpectedDocument()


def _doc_arguments(doc: LiveDoc | WrappedDoc | DocUnfilled, prefix: str = "") -> list[str]:
    if isinstance(doc, DocUnfilled):
        return [f"--{prefix}state", "unfilled"]
    return [f"--{prefix}machine", doc.machine, f"--{prefix}path", str(doc.path),
            f"--{prefix}state", "live" if isinstance(doc, LiveDoc) else "wrapped"]


def _verify_document_change(identity: StaffId, previous: LiveDoc | WrappedDoc,
                            destination: LiveDoc | WrappedDoc | DocUnfilled, conditional: bool) -> None:
    verify = cast(Callable[[StaffId, LiveDoc | WrappedDoc, LiveDoc | WrappedDoc | DocUnfilled, bool], None],
                  import_module("scripts.production.production_admission").verify_document_change)
    verify(identity, previous, destination, conditional)


def _require_document_change(row: StaffRow, destination: LiveDoc | WrappedDoc | DocUnfilled,
                             conditional: bool = False) -> None:
    from scripts.agents import remote

    previous = row.doc
    if base_kind(row.kind) != "showrunner" or isinstance(previous, DocUnfilled) or previous == destination:
        return
    if previous.machine == remote.local_machine() or (_file_override() and _file().resolve() != _default_file().resolve()):
        _verify_document_change(row.id, previous, destination, conditional)
        return
    arguments = ["verify-doc-change", row.id, *_doc_arguments(destination), *_doc_arguments(previous, "expected-")]
    if conditional:
        arguments.append("--conditional")
    _ = _remote(arguments, machine=remote.other_machine())


def set_doc(showrunner: StaffId, doc: LiveDoc | WrappedDoc, *,
            expected: LiveDoc | WrappedDoc | DocUnfilled | NoExpectedDocument = NO_EXPECTED_DOCUMENT) -> StaffRow:
    """Set the document through the authority and verify admitted changes on the document machine."""
    if not is_owner():
        arguments = ["set-doc", showrunner, *_doc_arguments(doc)]
        if not isinstance(expected, NoExpectedDocument):
            arguments.extend(_doc_arguments(expected, "expected-"))
        return _remote_row(arguments)

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, showrunner)
        if base_kind(row.kind) not in ("showrunner", "producer"):
            raise StaffRefused("set-doc requires a showrunner or producer")
        location = _document_for_owner(rows, row.id, doc) if base_kind(row.kind) == "showrunner" else doc
        if row.doc == location:
            return row
        conditional = not isinstance(expected, NoExpectedDocument)
        if conditional and row.doc != expected:
            raise StaffRefused(f"{showrunner}: the staff document differs from the expected binding")
        _require_document_change(row, location, conditional)
        changed = replace(row, doc=_keep_location_fields(location, row.doc))
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def require_stopped(identity: StaffId) -> None:
    """Removal cannot erase a live native session or uncertain process evidence."""
    _require_stopped(snapshot(), identity)


def _require_stopped(record: StaffSnapshot, identity: StaffId) -> None:
    target = record.by_id(identity)
    if target is None:
        return
    from scripts.message import session_records as sessions
    observed = sessions.session_liveness(target.current_session)
    if isinstance(observed, sessions.LiveSessionProcess):
        raise StaffRefused(f"{identity}: native session is live (pid {observed.pid}); stop it before removing its row")
    if isinstance(observed, sessions.SessionLivenessUnknown):
        raise StaffRefused(f"{identity}: native session state is uncertain: {observed.reason}")
    # Runtime collection sits above the writer, like the live display command.
    check = cast(Callable[[StaffSnapshot, StaffId], None],
                 import_module("scripts.production.staff_sources").require_worker_stopped)
    check(record, identity)


def set_producer_top_item(identity: StaffId, top_item: TopItem) -> StaffRow:
    """Name a producer's top priority List item. The caller checks the item."""
    return _write_producer_top_item(identity, top_item, clear=False)


def clear_producer_top_item(identity: StaffId, top_item: TopItem) -> StaffRow:
    """Clear the observed priority assignment."""
    return _write_producer_top_item(identity, top_item, clear=True)


def _write_producer_top_item(identity: StaffId, top_item: TopItem, *, clear: bool) -> StaffRow:
    if top_item.number < 1:
        raise StaffRefused("a top item is a List item number from 1")
    if not is_owner():
        arguments = ["set-producer-top-item", identity, f"--number={top_item.number}"]
        if clear:
            arguments.append(f"--clear={top_item.revision}")
        return _remote_row(arguments)

    def edit(rows: list[StaffRow]) -> StaffRow:
        row = _required(rows, identity)
        if base_kind(row.kind) != "producer" or row.awaits_legacy_removal:
            raise StaffRefused(f"{row.name}: a top item requires an active producer")
        if clear:
            if isinstance(row.top_item, NoTopItem):
                return row
            if row.top_item.number != top_item.number:
                raise StaffRefused(f"{row.name} has a different top priority item")
            if row.top_item.revision != top_item.revision:
                raise StaffRefused(f"{row.name}'s top priority changed. Open the item again.")
        if not clear and isinstance(row.top_item, TopItem) and row.top_item.number == top_item.number:
            return row
        changed = replace(row, top_item=NoTopItem() if clear else top_item.next_assignment())
        rows[rows.index(row)] = changed
        return changed

    return _transaction(edit)


def settle_priority_request(key: PriorityRequestKey,
                            command: ApplyPriorityRequest | RefuseUnappliedPriority) -> PriorityRequestOutcome:
    """Read the final proof or write it with the priority change."""
    if not is_owner():
        arguments = ["settle-priority-request"]
        if isinstance(command, ApplyPriorityRequest):
            arguments += [f"--producer={command.producer}", f"--number={command.item.number}"]
            if command.keep_revision:
                arguments.append("--keep-revision")
        result = _remote(arguments, input_text=key.value)
        if isinstance(result, str) and result in (PriorityRequestOutcome.SAVED, PriorityRequestOutcome.NOT_SAVED):
            return PriorityRequestOutcome(result)
        raise StaffUnreadable("invalid priority request outcome")

    def edit(rows: list[StaffRow], _pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt],
             proofs: dict[PriorityRequestKey, PriorityRequestOutcome]) -> PriorityRequestOutcome:
        existing = proofs.get(key)
        if existing is not None:
            return existing
        outcome = PriorityRequestOutcome.NOT_SAVED
        if isinstance(command, ApplyPriorityRequest) and command.item.number > 0:
            row = _row_by_id(rows, command.producer)
            if row is not None and base_kind(row.kind) == "producer" and not row.awaits_legacy_removal:
                if not (command.keep_revision and isinstance(row.top_item, TopItem)
                        and row.top_item.number == command.item.number):
                    rows[rows.index(row)] = replace(row, top_item=command.item.next_assignment())
                outcome = PriorityRequestOutcome.SAVED
        proofs[key] = outcome
        return outcome

    return _staff_transaction(edit)


def forget_retired_producer_state(row: StaffRow) -> None:
    """Remove the retired producer's idle locks."""
    _prune_slot_file(row.id)
    for name in row.current_and_former_names:
        _prune_slot_file("producer-first-" + name)
        _prune_slot_file("producer-marker-" + name.casefold())


class DutyMove(NamedTuple):
    previous: str
    destination: str


def _duty_kinds(duty: Duty) -> tuple[Kind, ...]:
    if kind := DUTY_KINDS.get(duty):
        return (kind,)
    return ("unit",) if duty in DELIVERY_FAMILY else ("unit", "showrunner", "producer")


def duty_move_command(duty: Duty) -> str:
    return f"agents duty move {duty} --to STAFF"


class DeliveryLock(NamedTuple):
    """A delivery duty keeps its holder on one family, because mail of that family waits for the holder."""

    name: str
    duty: Duty

    @property
    def family(self) -> str:
        return DELIVERY_FAMILY[self.duty].capitalize()

    @property
    def move_command(self) -> str:
        return duty_move_command(self.duty)

    @property
    def refusal(self) -> str:
        return (f"{self.name} delivers mail for {self.family}. Choose a {self.family} model, "
                f"or move the duty first: {self.move_command}.")

    @property
    def left_out(self) -> str:
        return (f"{self.name} stays on {self.family}, because it delivers mail for {self.family}. "
                f"To change it, move the duty first: {self.move_command}.")

    @property
    def exited(self) -> str:
        return (f"Urgent mail for {self.family} waits until {self.name} runs again or the duty moves: "
                f"{self.move_command}.")


def delivery_locks(row: StaffRow, *, leaving_for: str = "") -> tuple[DeliveryLock, ...]:
    """The locks of a delivery holder. With a new family, only the locks that forbid it."""
    return tuple(DeliveryLock(row.name, duty) for duty in row.duties
                 if duty in DELIVERY_FAMILY and leaving_for != DELIVERY_FAMILY[duty])


def require_delivery_family(member: StaffId, family: str) -> None:
    """Refuse a program change that takes a delivery holder off the family of its duty."""
    row = authority_snapshot().by_id(member)
    for lock in delivery_locks(row, leaving_for=family) if row is not None else ():
        raise StaffRefused(lock.refusal)


def require_delivery_holder(row: StaffRow, duty: Duty) -> None:
    """Refuse a holder that is not proved to run on the family of the duty."""
    family = DELIVERY_FAMILY.get(duty)
    if family is None:
        return
    if isinstance(row.ownership, RecordedOwnership) and row.ownership.fenced:
        raise StaffRefused(f"{row.name} changes its program now. {duty} needs a unit on {family.capitalize()}.")
    actual = _profile_registry().member_family(row)
    if actual != family:
        reason = f"The family of {row.name} is unknown" if actual == "assigned" else f"{row.name} runs on {actual.capitalize()}"
        raise StaffRefused(f"{reason}. {duty} needs a unit on {family.capitalize()}.")


def can_take_duty(row: StaffRow, duties: Iterable[Duty] = ()) -> bool:
    """Tell if the row can hold each duty. A duty can limit the kind and the family of its holder."""
    if row.kind not in ("unit", "showrunner", "producer") or not _current_staff_row(row) or isinstance(row.exited, Exited):
        return False
    try:
        for duty in duties:
            if row.kind not in _duty_kinds(duty):
                return False
            require_delivery_holder(row, duty)
    except StaffRefused:
        return False
    return True


def _duty_recipient(record: StaffSnapshot, duty: Duty, to: str, *, holder: StaffId | None = None) -> StaffRow:
    """Return the member that can take the duty from the holder, or refuse it."""
    new = record.resolve_member_reference(to)
    kinds = _duty_kinds(duty)
    if (not isinstance(new, StaffRow) or to not in (new.id, new.name) or not can_take_duty(new)
            or new.kind not in kinds):
        allowed = kinds[0] if len(kinds) == 1 else "unit, showrunner, or producer"
        raise StaffRefused(f"{to}: choose an active {allowed} by staff ID or unique name")
    require_delivery_holder(new, duty)
    if new.id == holder:
        raise StaffRefused(f"{to}: choose another staff member to take the duty")
    return new


def move_duty(duty: Duty, to: str, *, expected_holder: StaffId | None = None) -> DutyMove:
    """Move the duty in one write to the staff authority."""
    if not is_owner():
        arguments = ["move-duty", duty.value, f"--to={to}"]
        if expected_holder is not None:
            arguments.append(f"--from={expected_holder}")
        result = _remote(arguments)
        if isinstance(result, list):
            match cast(list[object], result):
                case [str() as previous, str() as destination]:
                    return DutyMove(previous, destination)
                case _:
                    pass
        raise StaffUnreadable("invalid staff duty move result")

    def edit(rows: list[StaffRow], _pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> DutyMove:
        record = StaffSnapshot(tuple(rows))
        old = duty_holder(record, duty)
        new = _duty_recipient(record, duty, to, holder=expected_holder)
        if expected_holder is not None and (not isinstance(old, StaffRow) or old.id != expected_holder):
            raise StaffRefused(f"{duty}: the holder changed. Run the retirement again.")
        if old != new:
            if isinstance(old, StaffRow):
                rows[rows.index(old)] = replace(old, duties=tuple(value for value in old.duties if value != duty))
            rows[rows.index(new)] = replace(new, duties=(*new.duties, duty))
        return DutyMove(old.name if isinstance(old, StaffRow) else "none", new.name)

    return _record_transaction(edit, report_unchanged=False)


def without_duties(row: StaffRow) -> StaffRow:
    """The row as the staff record has it after its duties move to other staff."""
    return replace(row, duties=(), delivery_generation=NoDeliveryGeneration())


def _require_known_retirement_duties(row: StaffRow) -> None:
    if row.unknown_duties:
        names = ", ".join(repr(name) for name in row.unknown_duties)
        raise StaffRefused(f"{row.name} holds duties unknown to this copy: {names}. Run retirement from a current copy.")


def _named_duty_recipients(duties: Sequence[Duty], to: Sequence[str]) -> dict[Duty, str]:
    """Read STAFF for all duties and DUTY=STAFF for one duty. A named duty wins over STAFF."""
    shared: dict[Duty, str] = {}
    named: dict[Duty, str] = {}
    for value in to:
        name, separator, target = value.partition("=")
        chosen = named if separator else shared
        covered = [duty for duty in duties if not separator or duty == name]
        if not covered:
            raise StaffRefused(f"{value}: choose one of these duties: {', '.join(duties)}")
        if any(duty in chosen for duty in covered):
            raise StaffRefused(f"{value}: give one staff member for each duty")
        chosen.update(dict.fromkeys(covered, target if separator else value))
    return shared | named


def _missing_duty_recipients(record: StaffSnapshot, row: StaffRow, duties: Sequence[Duty], to: Sequence[str],
                             list_to: str | None) -> StaffRefused:
    """Name the eligible staff, and give the complete command."""
    def eligible(wanted: Sequence[Duty]) -> list[StaffRow]:
        return sorted((member for member in record.rows if member.id != row.id and can_take_duty(member, wanted)),
                      key=lambda member: (member.kind, record.qualified_name(member), member.id))

    command = ["agents", "retire", row.id]
    if list_to is not None:
        command.extend(("--to", list_to))
    for value in to:
        command.extend(("--duty-to", value))
    recipients: list[str] = []
    split = len(duties) > 1 and not eligible(duties)
    for wanted in [(duty,) for duty in duties] if split else [tuple(duties)]:
        candidates = eligible(wanted)
        names = ", ".join(f"{member.kind} {record.qualified_name(member)} ({member.id})" for member in candidates)
        subject = f" for {wanted[0]}" if split else ""
        recipients.append(f"Eligible staff{subject} are {names}." if names else
                          f"No active staff can receive {wanted[0] if split else 'duties'}.")
        choice = candidates[0].id if candidates else "<staff>"
        command.extend(("--duty-to", f"{wanted[0]}={choice}" if split else choice))
    return StaffRefused(f"{row.name} holds {', '.join(row.duties)}. {' '.join(recipients)} Run {shlex.join(command)}.")


def retirement_duties(row: StaffRow) -> tuple[Duty, ...]:
    """Return the duties that retirement must transfer."""
    _require_known_retirement_duties(row)
    return tuple(dict.fromkeys(row.duties)) if _current_staff_row(row) else ()


def retirement_duty_recipients(record: StaffSnapshot, row: StaffRow, to: Sequence[str] = (), *,
                               list_to: str | None = None) -> dict[Duty, StaffId]:
    """Check all recipients and return their staff IDs in transfer order."""
    duties = retirement_duties(row)
    if not duties:
        return {}
    recipients = _named_duty_recipients(duties, to)
    if missing := [duty for duty in duties if duty not in recipients]:
        raise _missing_duty_recipients(record, row, missing, to, list_to)
    return {duty: _duty_recipient(record, duty, target, holder=row.id).id for duty, target in recipients.items()}


def hand_over_retirement_duties(record: StaffSnapshot, row: StaffRow, to: Sequence[str] = (), *,
                               list_to: str | None = None) -> bool:
    """Check all recipients before the first move."""
    recipients = retirement_duty_recipients(record, row, to, list_to=list_to)
    for duty, target in recipients.items():
        _ = move_duty(duty, target, expected_holder=row.id)
    return bool(recipients)


def retire(staff_id: StaffId) -> StaffRow | None:
    owner = is_owner()
    if not owner:
        value = _remote(["retire", staff_id])
        removed = None if value is None else StaffRow.from_json(value)
    else:
        require_stopped(staff_id)
        removed = _retirement_transaction(lambda rows: _retire_row(rows, staff_id))
    if removed is not None:
        _forget_members((removed,))
        # A caller with the row lock removes this state after local cleanup.
        if base_kind(removed.kind) == "producer" and not _joined_operation(*_row_lock(staff_id)):
            forget_retired_producer_state(removed)
        if owner and removed.kind == "worker":
            cleanup = cast(Callable[[Sequence[StaffRow]], None],
                           import_module("scripts.agents.shutdown").cleanup_without_retirement_journal)
            try:
                cleanup((removed,))
            except (StaffRefused, OSError, ValueError) as error:
                reason = " ".join(str(error).splitlines())
                print(f"staff: retired {removed.name} ({removed.id}). The model row stays. {reason}", file=sys.stderr)
    return removed


def retire_unit(expected: StaffRow, *, expected_workers: Sequence[StaffRow] | None = None) -> None:
    """Remove a unit and its stopped workers after checkout and pane cleanup."""
    with slot_operation(expected.id, expected.name), ExitStack() as locks:
        record = authority_snapshot()
        row = record.by_id(expected.id)
        if row is None:
            return
        if base_kind(row.kind) != "unit" or row.to_json() != expected.to_json():
            raise StaffRefused(f"{expected.name}: the unit changed before retirement")
        workers = record.children(row.id, "worker")
        if expected_workers is not None and {worker.id: worker.to_json() for worker in workers} != {
                worker.id: worker.to_json() for worker in expected_workers}:
            raise StaffRefused(f"{row.name}: the unit's workers changed before retirement")
        for worker in workers:
            _ = locks.enter_context(slot_operation(worker.id, worker.name))
        if not is_owner():
            for member in (row, *workers):
                _require_stopped(record, member.id)
            _ = _remote(["remove-unit-record", expected.id, "--expected-row", json.dumps(expected.to_json()),
                         "--expected-workers", json.dumps([worker.to_json() for worker in workers])])
            _forget_members((row, *workers))
            return
        members = {member.id: member for member in (row, *workers)}
        _record_transaction(lambda rows, pending, cleanup: _remove_unit_members(rows, pending, row, members))
    _forget_members(members.values())


def remove_unit_for_retirement(unit: StaffRow, parent: StaffRow, workers: Sequence[StaffRow], token: str, *,
                               claim_path: Path | None = None) -> None:
    """Publish absence and the cleanup receipt in one staff write."""
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise StaffRefused("invalid retirement cleanup token")
    location = unit.worktree
    claim = (RetirementCheckoutClaim(token, worktree_host(location.machine),
                                    location.path.resolve() if claim_path is None else claim_path, location.path)
             if not isinstance(location, WorktreeUnfilled) else token)
    if not is_owner():
        _ = _remote(["retirement-cleanup", unit.id, "remove", token], input_text=json.dumps({
            "unit": unit.to_json(), "parent": parent.to_json(), "workers": [worker.to_json() for worker in workers],
            **({"claim_path": str(claim.path)} if isinstance(claim, RetirementCheckoutClaim) else {}),
        }))
        _forget_members((unit, *workers))
        return

    members = {member.id: member for member in (unit, *workers)}

    def edit(rows: list[StaffRow], pending: set[StaffId], cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
        if (isinstance(claim, RetirementCheckoutClaim) and cleanup.get(unit.id) == token
                and _row_by_id(rows, unit.id) is None):
            # Claim the checkout before a retry uses a receipt from an older version.
            if any(isinstance(row.worktree, PresentWorktree) and _claim_holds_worktree(claim, row.worktree)
                   for row in rows):
                raise StaffRefused(f"{claim.path}: another member holds the worktree")
            cleanup[unit.id] = claim
            return
        current = _required(rows, unit.id)
        if (base_kind(unit.kind) != "unit" or current.to_json() != unit.to_json() or base_kind(parent.kind) != "showrunner"
                or current.parent != ReportsTo(parent.id) or (owner := _row_by_id(rows, parent.id)) is None
                or owner.to_json() != parent.to_json()):
            raise StaffRefused(f"{unit.name}: the unit or its production changed before retirement")
        if (any(base_kind(worker.kind) != "worker" or not worker.reports_to(unit.id) for worker in workers)
                or {row.id: row.to_json() for row in rows if row.reports_to(unit.id)} != {
                    worker.id: worker.to_json() for worker in workers}):
            raise StaffRefused(f"{unit.name}: the unit's workers changed before retirement")
        if unit.id in cleanup:
            raise StaffRefused(f"{unit.name}: a retirement cleanup receipt already exists")
        rows[:] = [row for row in rows if row.id not in members]
        pending.difference_update(members)
        cleanup[unit.id] = claim

    _record_transaction(edit)
    _forget_members(members.values())


def require_showrunner_retirable(showrunner: StaffRow, rows: Sequence[StaffRow]) -> None:
    children = [row for row in rows if row.reports_to(showrunner.id)]
    units = sorted(row.name for row in children
                   if base_kind(row.kind) == "unit" and not isinstance(row.worktree, RemovedWorktree))
    showrunners = sorted(row.name for row in children if base_kind(row.kind) == "showrunner")
    reasons: list[str] = []
    if units:
        reasons.append(f"Retire or transfer these units first: {', '.join(units)}.")
    if showrunners:
        reasons.append(f"Detach or retire these child showrunners first: {', '.join(showrunners)}.")
    if reasons:
        raise StaffRefused(f"{showrunner.name}: {' '.join(reasons)}")


def remove_showrunner_for_retirement(showrunner: StaffRow, workers: Sequence[StaffRow], token: str) -> None:
    """Remove the showrunner and its workers with one cleanup receipt."""
    if base_kind(showrunner.kind) != "showrunner" or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise StaffRefused("invalid showrunner retirement receipt")
    if isinstance(showrunner.doc, DocUnfilled):
        raise StaffRefused(f"{showrunner.name}: the showrunner's session machine is unknown")
    test_names = showrunner.current_and_former_names if showrunner.kind == "test_showrunner" else ()
    receipt = ShowrunnerRetirementReceipt(token, showrunner.doc.machine, test_names)
    if not is_owner():
        _ = _remote(["retirement-cleanup", showrunner.id, "remove-showrunner", token], input_text=json.dumps({
            "showrunner": showrunner.to_json(), "workers": [worker.to_json() for worker in workers],
        }))
    else:
        def edit(rows: list[StaffRow], pending: set[StaffId], cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
            if _required(rows, showrunner.id).to_json() != showrunner.to_json():
                raise StaffRefused(f"{showrunner.name}: the showrunner changed before retirement")
            require_showrunner_retirable(showrunner, rows)
            retired = sorted(row.name for row in rows if base_kind(row.kind) == "unit" and row.reports_to(showrunner.id))
            if retired:
                raise StaffRefused(f"{showrunner.name}: retired unit records remain: {', '.join(retired)}")
            pending_copies = sorted(identity for identity, pending_receipt in cleanup.items()
                                    if isinstance(pending_receipt, RetiredUnitCopyCleanup)
                                    and pending_receipt.parent == showrunner.id)
            if pending_copies:
                raise StaffRefused(f"{showrunner.name}: copy cleanup pending for {', '.join(pending_copies)}")
            actual = {row.id: row.to_json() for row in rows if base_kind(row.kind) == "worker" and row.reports_to(showrunner.id)}
            if actual != {worker.id: worker.to_json() for worker in workers}:
                raise StaffRefused(f"{showrunner.name}: the showrunner's workers changed before retirement")
            if showrunner.id in cleanup:
                raise StaffRefused(f"{showrunner.name}: a retirement cleanup receipt already exists")
            members = {showrunner.id, *actual}
            rows[:] = [row for row in rows if row.id not in members]
            pending.difference_update(members)
            cleanup[showrunner.id] = receipt

        _record_transaction(edit)


@dataclass(frozen=True)
class RetiredCopyCleanupRequest:
    owner: StaffId
    token: str
    machine: str

    def __post_init__(self) -> None:
        if (not _valid_id(self.owner) or not re.fullmatch(r"[0-9a-f]{32}", self.token)
                or not self.machine or self.machine != worktree_host(self.machine)):
            raise ValueError("invalid retired copy cleanup request")

    def current_receipt(self, record: StaffSnapshot) -> RetiredUnitCopyCleanup | None:
        receipt = record.retirement_cleanup.get(self.owner)
        if (isinstance(receipt, RetiredUnitCopyCleanup) and receipt.token == self.token
                and receipt.machine == self.machine and self.owner in receipt.members
                and not any({row.id, row.current_session} & receipt.reserved_ids for row in record.all_rows)):
            return receipt
        return None

    def state(self, record: StaffSnapshot) -> CopyCleanupState:
        if self.current_receipt(record) is not None:
            return CopyCleanupState.CURRENT
        if self.owner not in record.retirement_cleanup and record.by_id(self.owner) is None:
            return CopyCleanupState.COMPLETE
        return CopyCleanupState.SUPERSEDED


class CopyCleanupState(Enum):
    CURRENT = "current"
    COMPLETE = "complete"
    SUPERSEDED = "superseded"


class _CopyCleanupNoLongerCurrent(Exception):
    """The authority no longer has the request's receipt."""

    def __init__(self, state: CopyCleanupState) -> None:
        super().__init__(state.value)
        self.state: CopyCleanupState = state


def confirm_retired_copy_cleanup(request: RetiredCopyCleanupRequest) -> CopyCleanupState:
    """Confirm the receipt and sync its publication before any copy removal."""
    return _retired_copy_cleanup_transaction(request, "confirm-copy")


def finish_retired_copy_cleanup(request: RetiredCopyCleanupRequest) -> CopyCleanupState:
    """Clear the matching receipt and report the result of that transaction."""
    return _retired_copy_cleanup_transaction(request, "finish-copy")


def _retired_copy_cleanup_transaction(
    request: RetiredCopyCleanupRequest, action: Literal["confirm-copy", "finish-copy"],
) -> CopyCleanupState:
    if not is_owner():
        response = _remote(["retirement-cleanup", request.owner, action, request.token,
                            "--cleanup-machine", request.machine])
        try:
            return CopyCleanupState(response)
        except ValueError as error:
            raise StaffUnreadable("invalid copy cleanup result") from error

    def edit(rows: list[StaffRow], pending: set[StaffId],
             cleanup: dict[StaffId, RetirementCleanupReceipt]) -> CopyCleanupState:
        state = request.state(StaffSnapshot(tuple(rows), tuple(sorted(pending)), retirement_cleanup=cleanup))
        if state is not CopyCleanupState.CURRENT:
            raise _CopyCleanupNoLongerCurrent(state)
        if action == "finish-copy":
            del cleanup[request.owner]
            return CopyCleanupState.COMPLETE
        return state

    try:
        return _record_transaction(edit, report_unchanged=False)
    except _CopyCleanupNoLongerCurrent as error:
        return error.state


def finish_unit_retirement(identity: StaffId, token: str, *, restart_members: Sequence[StaffId] = ()) -> None:
    """Remove the receipt for completed cleanup."""
    if not is_owner():
        _ = _remote(["retirement-cleanup", identity, "finish", token,
                     *(f"--restart-member={member}" for member in restart_members)])
        return

    cleaned_receipt = _load(initial=True).retirement_cleanup.get(identity) if restart_members else None
    if isinstance(cleaned_receipt, ShowrunnerRetirementReceipt):
        if cleaned_receipt.token != token or identity not in restart_members:
            raise StaffRefused(f"{identity}: the showrunner cleanup receipt does not match")
        _forget_restart(list(restart_members), require_success=True)

    def edit(_rows: list[StaffRow], _pending: set[StaffId], cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
        receipt = cleanup.get(identity)
        if isinstance(receipt, ShowrunnerRetirementReceipt):
            if receipt != cleaned_receipt:
                raise StaffRefused(f"{identity}: the showrunner cleanup receipt does not match")
            del cleanup[identity]
        elif (receipt.token if isinstance(receipt, (RetirementCheckoutClaim, RetiredUnitCopyCleanup)) else receipt) == token:
            del cleanup[identity]

    _record_transaction(edit)


def _remove_unit_members(rows: list[StaffRow], pending: set[StaffId], unit: StaffRow,
                         members: dict[StaffId, StaffRow]) -> None:
    if (any((current := _row_by_id(rows, identity)) is None or current.to_json() != member.to_json()
            for identity, member in members.items())
            or any(member.reports_to(unit.id) and member.id not in members for member in rows)):
        raise StaffRefused(f"{unit.name}: the unit or its workers changed before retirement")
    record = authority_snapshot()
    for identity in members:
        _require_stopped(record, identity)
    rows[:] = [member for member in rows if member.id not in members]
    pending.difference_update(members)


@dataclass(frozen=True)
class OriginBranchAbsent:
    """The fetch origin has no ref for the retired branch."""


@dataclass(frozen=True)
class RetiredUnitOrigin:
    """The origin branch tip used to check the retired unit."""

    machine: str
    checkout: Path
    tip: str | OriginBranchAbsent


class RetiredUnitRemovalFailure(Enum):
    MEMBERS_CHANGED = "members-changed"
    MEMBER_BUSY = "member-busy"
    CHECK_FAILED = "check-failed"
    WRITE_UNCONFIRMED = "write-unconfirmed"


@dataclass(frozen=True)
class RetiredUnitRemovalRefused:
    reason: RetiredUnitRemovalFailure
    detail: str

    def to_json(self) -> dict[str, object]:
        return {"state": self.reason.value, "detail": self.detail}


@dataclass(frozen=True)
class RetiredUnitRemoved:
    cleanup: RetiredUnitCopyCleanup

    def to_json(self) -> dict[str, object]:
        return {"state": "cleanup-pending", "receipt": self.cleanup.to_json()}


@dataclass(frozen=True)
class RetiredUnitAlreadyAbsent:
    def to_json(self) -> dict[str, object]:
        return {"state": "complete"}


RetiredUnitRemoval = RetiredUnitRemoved | RetiredUnitAlreadyAbsent | RetiredUnitRemovalRefused


def read_retired_unit_removal(identity: StaffId, response: object) -> RetiredUnitRemoval:
    if not isinstance(response, dict):
        raise RetiredUnitRemovalUnconfirmed()
    fields = cast(dict[str, object], response)
    match fields:
        case {"state": "complete"}:
            return RetiredUnitAlreadyAbsent()
        case {"state": "cleanup-pending", "receipt": raw}:
            receipt = _retirement_receipt(raw)
            if isinstance(receipt, RetiredUnitCopyCleanup) and identity in receipt.members:
                return RetiredUnitRemoved(receipt)
        case {"state": str(state), "detail": str(detail)}:
            return RetiredUnitRemovalRefused(RetiredUnitRemovalFailure(state), detail)
        case _:
            pass
    raise RetiredUnitRemovalUnconfirmed()


class _RetiredUnitMembersChanged(StaffRefused):
    """The unit or its workers changed before publication."""


def remove_retired_unit(expected: StaffRow, origin: RetiredUnitOrigin) -> RetiredUnitRemoval:
    """Remove the rows and publish the copy cleanup receipt in one staff write."""
    from scripts.agents import worker_lifecycle

    try:
        return _remove_retired_unit(expected, origin)
    except _RetiredUnitMembersChanged as error:
        return RetiredUnitRemovalRefused(RetiredUnitRemovalFailure.MEMBERS_CHANGED, str(error))
    except StaffSlotBusy as error:
        return RetiredUnitRemovalRefused(RetiredUnitRemovalFailure.MEMBER_BUSY, str(error))
    except StaffRefused as error:
        return RetiredUnitRemovalRefused(RetiredUnitRemovalFailure.CHECK_FAILED, str(error))
    except (ValueError, StaffUnreadable, worker_lifecycle.OperationDeadlineExpired) as error:
        detail = str(error) if isinstance(error, StaffUnreadable) else str(RetiredUnitRemovalUnconfirmed())
        return RetiredUnitRemovalRefused(RetiredUnitRemovalFailure.WRITE_UNCONFIRMED, detail)


def _remove_retired_unit(expected: StaffRow, origin: RetiredUnitOrigin) -> RetiredUnitRemoval:
    location = expected.worktree
    if (base_kind(expected.kind) != "unit" or not isinstance(location, RemovedWorktree)
            or not isinstance(location.branch, ParkedBranch) or not isinstance(expected.parent, ReportsTo)):
        raise StaffRefused(f"{expected.name}: removal requires a retired unit with a recorded branch")
    branch = location.branch
    if not is_owner():
        reply = _remote(["remove-retired-unit"], input_text=json.dumps({
            "row": expected.to_json(), "machine": origin.machine, "checkout": str(origin.checkout),
            "tip": origin.tip if isinstance(origin.tip, str) else None,
        }))
        return read_retired_unit_removal(expected.id, reply)

    with operation(), slot_operation(expected.id, expected.name), ExitStack() as locks:
        record = authority_snapshot()
        unit = record.by_id(expected.id)
        if unit is None:
            receipt = record.retirement_cleanup.get(expected.id)
            if isinstance(receipt, RetiredUnitCopyCleanup):
                return RetiredUnitRemoved(receipt)
            return RetiredUnitAlreadyAbsent()
        if unit.to_json() != expected.to_json():
            raise _RetiredUnitMembersChanged(f"{expected.name}: the unit changed before removal")
        workers = record.children(unit.id, "worker")
        for worker in workers:
            _ = locks.enter_context(slot_operation(worker.id, worker.name))
        removed = (unit, *workers)
        members = {member.id: member.to_json() for member in removed}
        receipt = RetiredUnitCopyCleanup(uuid4().hex, worktree_host(location.machine), tuple(members),
                                         tuple(member.current_session for member in removed), expected.parent.id)
        for identity in members:
            require_stopped(identity)

        def edit(rows: list[StaffRow], pending: set[StaffId], cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
            if unit.id in cleanup:
                raise StaffRefused(f"{unit.name}: a retirement cleanup receipt already exists")
            current = {row.id: row.to_json() for row in rows if row.id == unit.id or row.reports_to(unit.id)}
            if current != members:
                raise _RetiredUnitMembersChanged(f"{unit.name}: the unit or its workers changed before removal")
            rows[:] = [row for row in rows if row.id not in members]
            pending.difference_update(members)
            cleanup[unit.id] = receipt

        def recheck() -> None:
            from scripts.agents import worker_lifecycle

            check = cast(Callable[[StaffId, ParkedBranch, RetiredUnitOrigin, RemovedWorktree], None],
                import_module("scripts.agents.shutdown").require_retired_record_unchanged)
            with worker_lifecycle.operation_deadline(timeout=_seconds("operation_lock_seconds") / 2):
                check(unit.id, branch, origin, location)

        _record_transaction(edit, before_replace=recheck)
    _forget_members(removed)
    return RetiredUnitRemoved(receipt)


def _forget_members(members: Iterable[StaffRow]) -> None:
    """Remove each removed member from the restart record and the failed start record of this machine."""
    removed = tuple(members)
    _forget_restart([member.id for member in removed])
    forget = cast(Callable[[list[str]], bool], import_module("scripts.agents.shutdown_failures").forget)
    try:
        _ = forget([member.current_session for member in removed])
    except (OSError, ValueError) as error:
        print(f"staff: failed start record anomaly: {error}", file=sys.stderr)


def _forget_restart(staff_ids: list[StaffId], *, require_success: bool = False) -> None:
    """A removed row never restarts, so its id leaves this machine's restart record."""
    # The restart record sits above the writer, like the runtime checks.
    forget = cast(Callable[[list[str]], None], import_module("scripts.agents.shutdown_record").forget)
    try:
        forget([str(staff_id) for staff_id in staff_ids])
    except (OSError, ValueError) as error:
        if require_success:
            raise
        print(f"staff: restart record anomaly: {error}", file=sys.stderr)


@dataclass(frozen=True)
class FixtureRemoved:
    """The stopped fixture tree no longer exists in the staff record."""

    row: StaffRow


@dataclass(frozen=True)
class FixtureAlreadyAbsent:
    """The staff record already has no selected fixture."""


def _remove_test_fixture(staff_id: StaffId) -> FixtureRemoved | FixtureAlreadyAbsent:  # pyright: ignore[reportUnusedFunction]
    """Remove a stopped fixture tree whose locations name test folders."""
    if not is_owner():
        raise StaffRefused("remove the fixture on the staff owner machine")
    record = snapshot()
    row = record.by_id(staff_id)
    if row is None:
        return FixtureAlreadyAbsent()
    selected = {row.id: row}
    while True:
        children = {candidate.id: candidate for candidate in record.rows
                    if isinstance(candidate.parent, ReportsTo) and candidate.parent.id in selected and candidate.id not in selected}
        if not children:
            break
        selected.update(children)
    from scripts.message import session_records as sessions

    for candidate in selected.values():
        locations = _location_paths(candidate)
        if not locations or not all(_under_test_root(path) for path in locations):
            raise StaffRefused(f"{candidate.id}: the location is not under a test root")
        observed = sessions.session_liveness(candidate.current_session)
        if not isinstance(observed, sessions.SessionNotLive):
            raise StaffRefused(f"{candidate.id}: the fixture conversation is live or unreadable")

    def edit(rows: list[StaffRow]) -> FixtureRemoved:
        if any(_row_by_id(rows, identity) != expected for identity, expected in selected.items()):
            raise StaffRefused(f"{staff_id}: the fixture changed before removal")
        if any(isinstance(candidate.parent, ReportsTo) and candidate.parent.id in selected and candidate.id not in selected for candidate in rows):
            raise StaffRefused(f"{staff_id}: the fixture gained a member before removal")
        rows[:] = [candidate for candidate in rows if candidate.id not in selected]
        return FixtureRemoved(row)

    removed = _transaction(edit)
    _forget_members(selected.values())
    return removed


def _retirement_transaction(edit: Callable[[list[StaffRow]], _Result], *, report_unchanged: bool = True) -> _Result:
    """Retry only the deferred unit that lost its last worker. Release the staff lock before taking unit locks."""
    from scripts.agents import worker_lifecycle

    def remove(rows: list[StaffRow], pending: set[StaffId],
               _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> tuple[_Result, StaffRow | None]:
        removed = edit(rows)
        if (isinstance(removed, StaffRow) and base_kind(removed.kind) == "worker"
                and isinstance(removed.parent, ReportsTo) and removed.parent.id in pending):
            parent = removed.parent.id
            row = _row_by_id(rows, parent)
            if row is not None and base_kind(row.kind) == "unit" and not any(child.reports_to(parent) for child in rows):
                return removed, row
        return removed, None

    result, unit = _record_transaction(remove, report_unchanged=report_unchanged)
    if unit is not None:
        try:
            record = authority_snapshot()
            if record.by_id(unit.id) == unit:
                _ = _retire_pending(record, (unit.id,))
        except worker_lifecycle.OperationDeadlineExpired:
            raise
        except (StaffRefused, OSError, ValueError) as error:
            print(f"staff: could not finish retirement of {unit.id}: {error}", file=sys.stderr)
    return result


def _retire_row(rows: list[StaffRow], staff_id: StaffId) -> StaffRow | None:
    row = _row_by_id(rows, staff_id)
    if row is None:
        return None
    if base_kind(row.kind) not in ("worker", "producer"):
        raise StaffRefused("retire requires a worker or producer; retain units and showrunners with their location state")
    rows.remove(row)
    return row


@contextmanager
def _lock_deferred_units(record: StaffSnapshot, ids: Sequence[StaffId]) -> Generator[dict[StaffId, StaffRow]]:
    """Take the unit locks before the staff record lock."""
    from scripts.agents import remote

    candidates = tuple(row for identity in sorted(set(ids))
                       if (row := record.by_id(identity)) is not None and base_kind(row.kind) == "unit"
                       and worktree_machine(row) == remote.local_machine()
                       and not any(child.reports_to(identity) for child in record.rows))
    checkouts = tuple(row.worktree.path for row in candidates if not isinstance(row.worktree, WorktreeUnfilled))
    with ExitStack() as locks:
        try:
            _ = locks.enter_context(_publication_files().hold_checkout_publication(*checkouts))
        except (OSError, ValueError) as error:
            print(f"staff: keeping pending units: {error}", file=sys.stderr)
            yield {}
            return
        locked: dict[StaffId, StaffRow] = {}
        for row in candidates:
            try:
                _ = locks.enter_context(slot_operation(row.id, row.name))
            except (OSError, StaffRefused) as error:
                print(f"staff: keeping {row.id}: {error}", file=sys.stderr)
            else:
                locked[row.id] = row
        yield locked


def _require_absent_checkout(path: Path) -> None:
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return
    raise StaffRefused(f"{path}: the worktree still exists")


def _retire_absent_unit(rows: list[StaffRow], pending: set[StaffId], row: StaffRow,
                        locked: Mapping[StaffId, StaffRow]) -> bool:
    """Remove a stopped unit after the checkout and branch checks pass."""
    from scripts.agents import remote

    if any(child.reports_to(row.id) for child in rows):
        return False
    location = row.worktree
    if isinstance(location, WorktreeUnfilled):
        print(f"staff: keeping {row.id}: worktree is unfilled", file=sys.stderr)
        return False
    if location.machine != remote.local_machine():
        print(f"staff: keeping {row.id}: waiting on worktree host {location.machine}", file=sys.stderr)
        return False
    try:
        _require_known_retirement_duties(row)
        expected = locked.get(row.id)
        if expected is None or expected.to_json() != row.to_json():
            raise StaffRefused("the unit or its workers changed before the retirement check")
        _require_absent_checkout(location.path)
        parent = _row_by_id(rows, row.parent.id) if isinstance(row.parent, ReportsTo) else None
        if parent is None or base_kind(parent.kind) != "showrunner" or isinstance(parent.doc, DocUnfilled):
            raise StaffRefused("the production document is unfilled")
        if parent.doc.machine != location.machine:
            raise StaffRefused(f"the production document is on {parent.doc.machine}")
        # The CLI and the runtime reader can load separate staff classes.
        check = cast(Callable[[dict[str, object], dict[str, object]], None],
                     import_module("scripts.production.production_lifecycle").require_deferred_branch)
        check(row.to_json(), parent.to_json())
        _require_absent_checkout(location.path)
        _remove_unit_members(rows, pending, row, {row.id: row})
        return True
    except (OSError, ValueError, StaffRefused) as error:
        print(f"staff: keeping {row.id}: {error}", file=sys.stderr)
    return False


def _wrap_pending_showrunner(rows: list[StaffRow], row: StaffRow) -> bool:
    """Wrap the document when no current unit or worker depends on the row."""
    if base_kind(row.kind) != "showrunner":
        raise StaffRefused("pending retirement is for units and showrunners")
    if any(child.reports_to(row.id) and (base_kind(child.kind) == "worker"
           or base_kind(child.kind) == "unit" and not isinstance(child.worktree, RemovedWorktree)) for child in rows):
        return False
    if isinstance(row.doc, DocUnfilled):
        print(f"staff: keeping {row.id}: doc is unfilled", file=sys.stderr)
        return False
    try:
        _require_known_retirement_duties(row)
    except StaffRefused as error:
        print(f"staff: keeping {row.id}: {error}", file=sys.stderr)
        return False
    destination = WrappedDoc(row.doc.machine, row.doc.path)
    _require_document_change(row, destination)
    rows[rows.index(row)] = replace(row, doc=_keep_location_fields(destination, row.doc))
    return True


def defer_retire(staff_ids: Sequence[StaffId]) -> None:
    """Remember members kept alive after their source records disappear."""
    if not is_owner():
        _ = _remote(["defer-retire", *staff_ids])
        return

    def edit(rows: list[StaffRow], pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> None:
        for staff_id in staff_ids:
            row = _row_by_id(rows, staff_id)
            if row is not None:
                if base_kind(row.kind) == "worker":
                    raise StaffRefused("pending retirement is for units and showrunners")
                pending.add(staff_id)

    _record_transaction(edit)


def retire_pending() -> tuple[StaffId, ...]:
    """Retire unheld units before showrunners, returning the remaining ids."""
    if not is_owner():
        value = _remote(["retire-pending"])
        if not isinstance(value, list) or any(not isinstance(item, str) or not _valid_id(item)
                                               for item in cast(list[object], value)):
            raise StaffUnreadable("invalid pending retirement ids")
        return tuple(StaffId(item) for item in cast(list[str], value))

    record = initial_snapshot()
    return _retire_pending(record, record.pending_retire)


def _retire_pending(record: StaffSnapshot, ids: Sequence[StaffId]) -> tuple[StaffId, ...]:
    """Check the requested members again under the staff lock."""
    removed: list[StaffRow] = []

    def edit(rows: list[StaffRow], pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> tuple[StaffId, ...]:
        selected = pending.intersection(ids)
        ordered = sorted(selected, key=lambda key: (0 if (row := _row_by_id(rows, key)) is None
                                                     or base_kind(row.kind) == "unit" else 1, key))
        for staff_id in ordered:
            row = _row_by_id(rows, staff_id)
            if row is None:
                pending.remove(staff_id)
            elif base_kind(row.kind) == "unit":
                if _retire_absent_unit(rows, pending, row, locked):
                    removed.append(row)
            elif _wrap_pending_showrunner(rows, row):
                pending.remove(staff_id)
        return tuple(sorted(pending))

    with _lock_deferred_units(record, ids) as locked:
        remaining = _record_transaction(edit)
    if removed:
        _forget_members(removed)
    return remaining


def apply_seed(seed_input: SeedInput) -> StaffSnapshot:
    """Apply source evidence in one transaction, preserving names matched by id."""
    if not is_owner():
        value = _remote(["apply-seed"], input_text=json.dumps(seed_input.to_json(), sort_keys=True))
        if not isinstance(value, dict):
            raise StaffUnreadable("staff snapshot must be an object")
        return _snapshot_value(cast(dict[str, object], value))

    removed: list[StaffRow] = []

    def edit(rows: list[StaffRow], pending: set[StaffId], _cleanup: dict[StaffId, RetirementCleanupReceipt]) -> StaffSnapshot:
        entries = {member.key: member for member in seed_input.members}
        if len(entries) != len(seed_input.members) or any(not key for key in entries):
            raise StaffRefused("seed member keys must be nonempty and unique")
        resolved: dict[str, StaffRow] = {}
        resolving: set[str] = set()

        def resolve(key: str) -> StaffRow:
            if key in resolved:
                return resolved[key]
            if key not in entries or key in resolving:
                raise StaffRefused(f"invalid seed parent reference: {key}")
            resolving.add(key)
            entry = entries[key]
            if entry.kind not in _KINDS:
                raise StaffRefused("invalid seed kind")
            if not isinstance(entry.match, NewSeedMember):
                row = _required(rows, entry.match)
                if row.kind != entry.kind:
                    raise StaffRefused(f"seed member has the wrong kind: {row.id}")
            elif base_kind(entry.kind) in ("showrunner", "producer"):
                row = next((row for row in rows if row.kind == entry.kind and row.name == entry.name), None)
                if row is None:
                    row = _ensure_row(rows, entry.kind, entry.name, StaffRoot(), runtime_id=entry.runtime_id)
            else:
                if not isinstance(entry.parent, SeedParent):
                    raise StaffRefused(f"a new seed {entry.kind} requires its parent")
                parent = resolve(entry.parent.key)
                allowed = _parent_kinds(entry.kind)
                if parent.kind not in allowed:
                    raise StaffRefused(f"a seed {entry.kind} requires a {' or '.join(allowed)} parent")
                row = _ensure_row(rows, entry.kind, entry.name, ReportsTo(parent.id), runtime_id=entry.runtime_id)
            if any(member.id == row.id for member in resolved.values()):
                raise StaffRefused(f"seed names a member more than once: {row.id}")
            resolved[key] = row
            resolving.remove(key)
            return row

        for key in entries:
            _ = resolve(key)
        for key, entry in entries.items():
            row = resolved[key]
            if isinstance(entry.parent, KeepSeedParent):
                continue
            parent = ReportsTo(resolve(entry.parent.key).id) if isinstance(entry.parent, SeedParent) else StaffRoot()
            rows[rows.index(row)] = replace(row, parent=parent)
        retained = {row.id for row in resolved.values()}
        for retirement in seed_input.retire:
            staff_id = retirement.staff_id
            row = _row_by_id(rows, staff_id)
            if row is None:
                continue
            if base_kind(row.kind) != "unit" or staff_id in retained:
                raise StaffRefused(f"seed can retire only an absent unit: {staff_id}")
            if row.parent != ReportsTo(retirement.parent):
                print(f"seed: keeping unit {row.name}: parent changed", file=sys.stderr)
            elif _retire_absent_unit(rows, pending, row, locked):
                removed.append(row)
            else:
                pending.add(staff_id)
        return StaffSnapshot(tuple(sorted(rows, key=lambda row: row.id)),
                             tuple(sorted(pending)))

    with _lock_deferred_units(initial_snapshot(), [item.staff_id for item in seed_input.retire]) as locked:
        result = _record_transaction(edit)
    if removed:
        _forget_members(removed)
    return result


def _paths(rows: list[StaffRow]) -> dict[StaffId, str]:
    indexed = {row.id: row for row in rows}
    paths: dict[StaffId, str] = {}
    for row in rows:
        chain: list[str] = [row.name]
        member = row
        while (base_kind(member.kind) not in ("showrunner", "producer") and isinstance(member.parent, ReportsTo)
               and member.parent.id in indexed):
            member = indexed[member.parent.id]
            chain.append(member.name)
        paths[row.id] = "/".join(reversed(chain))
    return paths


class _MoveCommand(Protocol):
    def __call__(self, target: str, new_showrunner: str, *, json_output: bool = False) -> int: ...


class _Arguments:
    profile_action: str = ""
    profile_id: str = ""
    profile_children: str = ""
    publication: str = ""
    publication_request: str = ""
    publication_purpose: str = ""
    expected_row: str = ""
    expected_workers: str = ""
    cleanup_action: str = ""
    cleanup_token: str = ""
    cleanup_machine: str = ""
    restart_member: list[str] = []
    creation_action: str = ""
    marker: str = ""
    number: str = ""
    clear: str | None = None
    duty_recipient: str = ""
    duty_holder: StaffId | None = None
    producer: str = ""
    keep_revision: bool = False
    hold_record: str = ""
    started_at: str = ""
    producer_start: str | None = None
    expected_owner_stdin: bool = False
    recover_committed: bool = False
    hold_write: str = HoldWrite.GUARDED
    resume_key: str = ""
    restore_pause: bool = False
    home: str = ""
    clone_of: str = ""
    runtime_id: str = ""
    new_id: str = ""
    value: str = ""
    only_unknown: bool = False
    verb: str = ""
    kind: Kind | None = None
    unit_type: UnitType | None = None
    unit_process: str = ""
    under: str | None = None
    target: str = ""
    previous: str = ""
    destination: str | None = None
    name: str = ""
    parent: str | None = None
    json: bool = False
    snapshot: bool = False
    gzip: bool = False
    live: bool = False
    row_write: bool = False
    worker_row: bool = False
    ids: list[str] = []
    machine: str = ""
    path: str = ""
    state: str = ""
    expected_state: str = ""
    expected_machine: str = ""
    expected_path: str = ""
    conditional: bool = False
    branch: str = ""
    expected_branch: str = ""
    worktree: list[str] | None = None
    doc: list[str] | None = None
    showrunner_log: str = ""

    def log_binding(self) -> ShowrunnerLog | ShowrunnerLogUnfilled:
        return ShowrunnerLog(Path(self.showrunner_log)) if self.showrunner_log else SHOWRUNNER_LOG_UNFILLED


def _parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--publication", default="", help=argparse.SUPPRESS)
    verbs = parser.add_subparsers(dest="verb", required=True)
    for command in ("publication-proof", "cancel-publication", "publication-unmanaged"):
        action = verbs.add_parser(command, help=argparse.SUPPRESS)
        _ = action.add_argument("publication_request")
        _ = action.add_argument("publication_purpose")
        _ = action.add_argument("--json", action="store_true")
    process_proof = verbs.add_parser("unit-process-proof", help=argparse.SUPPRESS)
    _ = process_proof.add_argument("machine")
    _ = process_proof.add_argument("unit_process")
    _ = process_proof.add_argument("--json", action="store_true")
    profiles = verbs.add_parser("profile-operation", help=argparse.SUPPRESS)
    _ = profiles.add_argument("profile_action", choices=("read-fence", "pending-conversion", "pending-rename", "recover-rename",
                                                         "recover-transfer", "transfer-delivery", "restore-directors"))
    _ = profiles.add_argument("--json", action="store_true")
    lock_status = verbs.add_parser("worktree-write-lock-status", help=argparse.SUPPRESS)
    _ = lock_status.add_argument("--json", action="store_true")
    for command in ("set-worker-role", "set-home"):
        fact = verbs.add_parser(command, help=argparse.SUPPRESS)
        _ = fact.add_argument("target")
        _ = fact.add_argument("value", choices=WORKER_ROLES if command == "set-worker-role" else None)
        if command == "set-home":
            _ = fact.add_argument("--only-unknown", action="store_true")
        _ = fact.add_argument("--json", action="store_true")
    for command in ("set-run", "clear-run"):
        run_parser = verbs.add_parser(command)
        _ = run_parser.add_argument("target")
        _ = run_parser.add_argument("path")
        _ = run_parser.add_argument("--json", action="store_true")
    hold = verbs.add_parser("set-hold", help=argparse.SUPPRESS)
    _ = hold.add_argument("target")
    _ = hold.add_argument("--state", choices=("paused", "exited", "active"), required=True)
    _ = hold.add_argument("--record", dest="hold_record", default="{}")
    _ = hold.add_argument("--hold-write", choices=tuple(HoldWrite), help=argparse.SUPPRESS)
    _ = hold.add_argument("--json", action="store_true")
    owner_write = verbs.add_parser("owner-write", help=argparse.SUPPRESS)
    _ = owner_write.add_argument("value", choices=("publish", "record-switch", "fence-switch", "publish-switch",
                                                   "end-switch", "reserve-delivery",
                                                   "start-delivery", "prove-delivery", "confirm-delivery",
                                                   "release-delivery", "import-assignment-delivery", "publish-job",
                                                   "bind-job", "retire-job", "reserve-job", "publish-job-reply",
                                                   "read-job-reply", "read-job-host"))
    _ = owner_write.add_argument("--json", action="store_true")
    start = verbs.add_parser("record-start", help=argparse.SUPPRESS)
    _ = start.add_argument("target")
    _ = start.add_argument("runtime_id")
    _ = start.add_argument("started_at")
    _ = start.add_argument("--producer-start", default="", help=argparse.SUPPRESS)
    _ = start.add_argument("--json", action="store_true")
    begin_resume_cmd = verbs.add_parser("begin-resume", help=argparse.SUPPRESS)
    _ = begin_resume_cmd.add_argument("target")
    _ = begin_resume_cmd.add_argument("--record", dest="hold_record", required=True)
    _ = begin_resume_cmd.add_argument("--hold-write", choices=(HoldWrite.OWNER,), help=argparse.SUPPRESS)
    _ = begin_resume_cmd.add_argument("--json", action="store_true")
    finish_resume_cmd = verbs.add_parser("finish-resume", help=argparse.SUPPRESS)
    _ = finish_resume_cmd.add_argument("target")
    _ = finish_resume_cmd.add_argument("--resume-key", required=True)
    _ = finish_resume_cmd.add_argument("--restore-pause", action="store_true")
    _ = finish_resume_cmd.add_argument("--hold-write", choices=(HoldWrite.OWNER,), help=argparse.SUPPRESS)
    _ = finish_resume_cmd.add_argument("--json", action="store_true")
    show = verbs.add_parser("show", help="show the production staff")
    _ = show.add_argument("--kind", choices=_KINDS)
    _ = show.add_argument("--live", action="store_true", help="show live member identities")
    _ = show.add_argument("--under", help="parent staff id or path")
    _ = show.add_argument("--snapshot", action="store_true", help=argparse.SUPPRESS)
    _ = show.add_argument("--gzip", action="store_true", help=argparse.SUPPRESS)
    get = verbs.add_parser("get", help="find a member by id, names path or worktree path")
    _ = get.add_argument("target")
    add = verbs.add_parser("ensure", help=argparse.SUPPRESS)
    _ = add.add_argument("kind", choices=_KINDS)
    _ = add.add_argument("--name", required=True)
    _ = add.add_argument("--parent")
    _ = add.add_argument("--unit-type", choices=UNIT_TYPES)
    _ = add.add_argument("--worktree", nargs=3, metavar=("MACHINE", "PATH", "STATE"))
    _ = add.add_argument("--unit-process", default="", help=argparse.SUPPRESS)
    _ = add.add_argument("--doc", nargs=3, metavar=("MACHINE", "PATH", "STATE"))
    _ = add.add_argument("--showrunner-log", default="")
    _ = add.add_argument("--row-write", action="store_true", help=argparse.SUPPRESS)
    for verb in ("create-session", "create-producer-clone"):
        create = verbs.add_parser(verb, help=argparse.SUPPRESS)
        _ = create.add_argument("target")
        for field_name in ("name", "machine", "path", "home"):
            _ = create.add_argument(f"--{field_name}", required=True)
        if verb == "create-producer-clone":
            _ = create.add_argument("--clone-of", required=True)
            _ = create.add_argument("--producer-start", help=argparse.SUPPRESS)
        _ = create.add_argument("--json", action="store_true")
    worker_parser = verbs.add_parser("ensure-worker", help=argparse.SUPPRESS)
    _ = worker_parser.add_argument("target")
    _ = worker_parser.add_argument("--name", required=True)
    _ = worker_parser.add_argument("--parent", required=True)
    _ = worker_parser.add_argument("--json", action="store_true")
    _ = worker_parser.add_argument("--row-write", action="store_true", help=argparse.SUPPRESS)
    unread = verbs.add_parser("request-unread", help=argparse.SUPPRESS)
    _ = unread.add_argument("target")
    _ = unread.add_argument("previous")
    _ = unread.add_argument("--json", action="store_true")
    session_parser = verbs.add_parser("update-current-session", help=argparse.SUPPRESS)
    _ = session_parser.add_argument("target")
    _ = session_parser.add_argument("new_id")
    _ = session_parser.add_argument("--home", default="")
    _ = session_parser.add_argument("--producer-start", help=argparse.SUPPRESS)
    _ = session_parser.add_argument("--json", action="store_true")
    _ = session_parser.add_argument("--row-write", action="store_true", help=argparse.SUPPRESS)
    _ = add.add_argument("--runtime-id", default="")
    _ = add.add_argument("--producer-start", help=argparse.SUPPRESS)
    transfer_parser = verbs.add_parser("transfer-producer", help=argparse.SUPPRESS)
    _ = transfer_parser.add_argument("target")
    _ = transfer_parser.add_argument("new_id")
    _ = transfer_parser.add_argument("--home", required=True)
    _ = transfer_parser.add_argument("--machine", required=True)
    _ = transfer_parser.add_argument("--path", required=True)
    _ = transfer_parser.add_argument("--json", action="store_true")
    _ = transfer_parser.add_argument("--producer-start", help=argparse.SUPPRESS)
    for writer in (add, session_parser):
        _ = writer.add_argument("--expected-owner-stdin", action="store_true", help=argparse.SUPPRESS)
        _ = writer.add_argument("--recover-committed", action="store_true", help=argparse.SUPPRESS)
    _ = transfer_parser.add_argument("--expected-owner-stdin", action="store_true", help=argparse.SUPPRESS)
    producer_top_item = verbs.add_parser("set-producer-top-item", help=argparse.SUPPRESS)
    _ = producer_top_item.add_argument("target")
    _ = producer_top_item.add_argument("--number", required=True, help="a List item number")
    _ = producer_top_item.add_argument("--clear", metavar="REVISION")
    _ = producer_top_item.add_argument("--json", action="store_true")
    for verb in ("set-code-mode", "clear-code-mode"):
        code_mode_parser = verbs.add_parser(verb, help=argparse.SUPPRESS)
        _ = code_mode_parser.add_argument("target")
        _ = code_mode_parser.add_argument("--json", action="store_true")
    priority_request = verbs.add_parser("settle-priority-request", help=argparse.SUPPRESS)
    _ = priority_request.add_argument("--producer", default="")
    _ = priority_request.add_argument("--number", default="")
    _ = priority_request.add_argument("--keep-revision", action="store_true")
    _ = priority_request.add_argument("--json", action="store_true")
    duty = verbs.add_parser("move-duty", help=argparse.SUPPRESS)
    _ = duty.add_argument("target", metavar="DUTY", choices=tuple(Duty))
    _ = duty.add_argument("--to", required=True, dest="duty_recipient")
    _ = duty.add_argument("--from", dest="duty_holder", type=StaffId)
    _ = duty.add_argument("--json", action="store_true")
    creation = verbs.add_parser("producer-creation", help=argparse.SUPPRESS)
    _ = creation.add_argument("creation_action", choices=("read", "claim", "finish", "read-named"))
    _ = creation.add_argument("--name", required=True)
    _ = creation.add_argument("--marker", default="")
    _ = creation.add_argument("--json", action="store_true")
    for command in ("promote-unit", "demote-showrunner"):
        director = verbs.add_parser(command, help=argparse.SUPPRESS)
        _ = director.add_argument("target")
        _ = director.add_argument("--name", required=True)
        _ = director.add_argument("--parent", required=True)
        _ = director.add_argument("--machine", required=True)
        _ = director.add_argument("--path", required=True)
        _ = director.add_argument("--json", action="store_true")
        if command == "demote-showrunner":
            _ = director.add_argument("--profile-id", default="", help=argparse.SUPPRESS)
            _ = director.add_argument("--profile-children", default="", help=argparse.SUPPRESS)
            _ = director.add_argument("--unit-type", choices=UNIT_TYPES, default="direct")
        else:
            _ = director.add_argument("--showrunner-log", default="")
    rename_parser = verbs.add_parser("rename", help=argparse.SUPPRESS)
    _ = rename_parser.add_argument("target")
    _ = rename_parser.add_argument("--name", required=True)
    _ = rename_parser.add_argument("--showrunner-log", default="")
    former_name = verbs.add_parser("add-former-name", help="record a name from before a rename")
    _ = former_name.add_argument("target", help="unit, producer or showrunner staff id")
    _ = former_name.add_argument("--name", required=True, help="former name")
    _ = former_name.add_argument("--json", action="store_true")
    move_parser = verbs.add_parser("move", help="move a unit and its live tab to another showrunner")
    _ = move_parser.add_argument("target", help="<showrunner production_name>/<unit>")
    _ = move_parser.add_argument("destination", nargs="?", help="new showrunner production_name")
    _ = move_parser.add_argument("--parent", help=argparse.SUPPRESS)
    retire_parser = verbs.add_parser("retire", help=argparse.SUPPRESS)
    _ = retire_parser.add_argument("target")
    _ = retire_parser.add_argument("--row-write", action="store_true", help=argparse.SUPPRESS)
    _ = retire_parser.add_argument("--worker-row", action="store_true", help=argparse.SUPPRESS)
    remove_unit = verbs.add_parser("remove-unit-record", help=argparse.SUPPRESS)
    _ = remove_unit.add_argument("target")
    _ = remove_unit.add_argument("--expected-row", required=True)
    _ = remove_unit.add_argument("--expected-workers", default="")
    _ = remove_unit.add_argument("--json", action="store_true")
    cleanup = verbs.add_parser("retirement-cleanup", help=argparse.SUPPRESS)
    _ = cleanup.add_argument("target")
    _ = cleanup.add_argument("cleanup_action", choices=("remove", "remove-showrunner", "finish", "confirm-copy", "finish-copy"))
    _ = cleanup.add_argument("cleanup_token")
    _ = cleanup.add_argument("--cleanup-machine", default="")
    _ = cleanup.add_argument("--restart-member", action="append")
    _ = cleanup.add_argument("--json", action="store_true")


    retired_unit_parser = verbs.add_parser("remove-retired-unit", help=argparse.SUPPRESS)
    _ = retired_unit_parser.add_argument("--json", action="store_true")
    apply_parser = verbs.add_parser("apply-seed", help=argparse.SUPPRESS)
    defer_parser = verbs.add_parser("defer-retire", help=argparse.SUPPRESS)
    _ = defer_parser.add_argument("ids", nargs="*")
    pending_parser = verbs.add_parser("retire-pending", help=argparse.SUPPRESS)
    location_parsers: list[argparse.ArgumentParser] = []
    for command, states in (("set-worktree", ("present", "removed")), ("set-doc", ("live", "wrapped")),
                            ("verify-doc-change", ("live", "wrapped", "unfilled"))):
        location_parser = verbs.add_parser(command)
        _ = location_parser.add_argument("target")
        _ = location_parser.add_argument("--machine", required=command != "verify-doc-change", default="")
        _ = location_parser.add_argument("--path", required=command != "verify-doc-change", default="")
        _ = location_parser.add_argument("--state", required=True, choices=states)
        if command == "set-worktree":
            _ = location_parser.add_argument("--unit-process", default="", help=argparse.SUPPRESS)
            _ = location_parser.add_argument("--expected-state", required=True, choices=("unfilled", "present", "removed"))
            _ = location_parser.add_argument("--expected-machine", default="")
            _ = location_parser.add_argument("--expected-path", default="")
            _ = location_parser.add_argument("--branch", default="")
            _ = location_parser.add_argument("--expected-branch", default="")
        else:
            _ = location_parser.add_argument("--expected-state", choices=("unfilled", "live", "wrapped"), default="")
            _ = location_parser.add_argument("--expected-machine", default="")
            _ = location_parser.add_argument("--expected-path", default="")
            if command == "verify-doc-change":
                _ = location_parser.add_argument("--conditional", action="store_true")
        location_parsers.append(location_parser)
    for verb in (*location_parsers, show, get, add, rename_parser, move_parser, retire_parser, apply_parser, defer_parser, pending_parser):
        _ = verb.add_argument("--json", action="store_true")
    return parser


def _parent(value: str | None) -> ReportsTo | StaffRoot:
    return StaffRoot() if value is None or value == "none" else ReportsTo(StaffId(value))


def _print_row(row: StaffRow, path: str) -> None:
    print(f"{row.id:<12}  {row.kind:<10}  {path}")


def _expected_document(arguments: _Arguments) -> LiveDoc | WrappedDoc | DocUnfilled | NoExpectedDocument:
    match arguments.expected_state:
        case "live":
            return LiveDoc(arguments.expected_machine, Path(arguments.expected_path))
        case "wrapped":
            return WrappedDoc(arguments.expected_machine, Path(arguments.expected_path))
        case "unfilled":
            return DOC_UNFILLED
        case _:
            return NO_EXPECTED_DOCUMENT


def _producer_start_argument(value: str | None) -> NativeOwnerStart | UnprovedNativeStart | Literal["probe"]:
    if value is None:
        return "probe"
    return NativeOwnerStart.decode(value) if value else UnprovedNativeStart()


def _mutate(arguments: _Arguments, seed_text: str) -> StaffRow | StaffSnapshot | RetiredUnitRemoval | tuple[StaffId, ...] | None:
    if arguments.verb == "record-start":
        if not is_owner():
            raise StaffRefused("the staff owner must record the start")
        started_at = datetime.fromisoformat(arguments.started_at)
        if started_at.tzinfo is None:
            raise StaffRefused("the start time must include its time zone")
        _record_session_start(StaffId(arguments.target), native_id(arguments.runtime_id), started_at,
                              NativeOwnerStart.decode(arguments.producer_start)
                              if arguments.producer_start else UnprovedNativeStart())
        return None
    if arguments.verb == "set-worker-role":
        return set_worker_role(StaffId(arguments.target), KnownWorkerRole(cast(WorkerRole, arguments.value)))
    if arguments.verb in ("set-run", "clear-run"):
        row = by_current_session(arguments.target)
        if row is None:
            raise StaffNotFound(StaffId(arguments.target))
        return (set_run(row.id, OpenRun(Path(arguments.path))) if arguments.verb == "set-run"
                else clear_run(row.id, Path(arguments.path)))
    if arguments.verb == "set-home":
        return set_home(StaffId(arguments.target), SessionHome(Path(arguments.value).absolute()),
                        only_unknown=arguments.only_unknown)
    if arguments.verb == "set-hold":
        hold = (Paused.from_json(_decode(arguments.hold_record)) if arguments.state == "paused" else
                Exited.from_json(_decode(arguments.hold_record)) if arguments.state == "exited" else Active())
        if arguments.hold_write in (HoldWrite.OWNER, HoldWrite.PRESERVE_MESSAGES):
            return _write_hold(arguments.target, hold, HoldWrite(arguments.hold_write))
        return set_hold(arguments.target, hold)
    if arguments.verb == "begin-resume":
        pause = Paused.from_json(_decode(arguments.hold_record))
        change = _write_begin_resume if arguments.hold_write == HoldWrite.OWNER else begin_resume
        return change(StaffId(arguments.target), pause)
    if arguments.verb == "finish-resume":
        finish = _write_finish_resume if arguments.hold_write == HoldWrite.OWNER else finish_resume
        return finish(StaffId(arguments.target), arguments.resume_key, restore_pause=arguments.restore_pause)
    if arguments.verb == "create-session":
        return create_session(arguments.name, arguments.target,
                              SessionLaunchFolder(arguments.machine, Path(arguments.path)), SessionHome(Path(arguments.home)))
    if arguments.verb == "create-producer-clone":
        # The clone admission reads the creation marker, so its code sits above staff.
        admit_clone = cast(Callable[[str, str, ProducerClone, PresentWorktree, SessionHome], StaffRow],
                           import_module("scripts.agents.producer_creation").admit_clone)
        proof = _clone_start.set(_producer_start_argument(arguments.producer_start or ""))
        try:
            return admit_clone(arguments.name, arguments.target, ProducerClone(StaffId(arguments.clone_of)),
                               PresentWorktree(arguments.machine, Path(arguments.path)), SessionHome(Path(arguments.home)))
        finally:
            _clone_start.reset(proof)
    if arguments.verb == "ensure-worker":
        assert arguments.parent is not None
        return ensure_worker(native_id(arguments.target), arguments.name, StaffId(arguments.parent))
    if arguments.verb == "update-current-session":
        home = SessionHome(Path(arguments.home)) if arguments.home else HomeUnknown()
        return update_current_session(StaffId(arguments.target), native_id(arguments.new_id), home=home,
                                      expected_owner=StaffRow.from_json(_decode(seed_text))
                                      if arguments.expected_owner_stdin else None,
                                      owner_start=_producer_start_argument(arguments.producer_start),
                                      recover_committed=arguments.recover_committed)
    if arguments.verb == "set-code-mode":
        return set_code_mode(StaffId(arguments.target))
    if arguments.verb == "clear-code-mode":
        return clear_code_mode(StaffId(arguments.target))
    if arguments.verb == "set-producer-top-item":
        if not (arguments.number.isascii() and arguments.number.isdecimal()):
            raise StaffRefused("--number takes a List item number")
        identity = StaffId(arguments.target)
        number = int(arguments.number)
        if arguments.clear is not None:
            return clear_producer_top_item(identity, TopItem(number, read_priority_revision(arguments.clear)))
        return set_producer_top_item(identity, TopItem(number))
    if arguments.verb == "transfer-producer":
        return transfer_producer(StaffId(arguments.target), native_id(arguments.new_id),
                                 SessionHome(Path(arguments.home).absolute()),
                                 PresentWorktree(arguments.machine, Path(arguments.path)),
                                 producer_start=_producer_start_argument(arguments.producer_start or ""),
                                 expected_owner=StaffRow.from_json(_decode(seed_text))
                                 if arguments.expected_owner_stdin else None)
    if arguments.verb == "set-worktree":
        worktree = (PresentWorktree(arguments.machine, Path(arguments.path)) if arguments.state == "present"
                    else RemovedWorktree(arguments.machine, Path(arguments.path),
                                         ParkedBranch(arguments.branch) if arguments.branch else BranchUnrecorded()))
        expected = (WorktreeUnfilled() if arguments.expected_state == "unfilled" else
                    PresentWorktree(arguments.expected_machine, Path(arguments.expected_path))
                    if arguments.expected_state == "present" else
                    RemovedWorktree(arguments.expected_machine, Path(arguments.expected_path),
                                    ParkedBranch(arguments.expected_branch) if arguments.expected_branch else BranchUnrecorded()))
        return set_worktree(StaffId(arguments.target), worktree, expected=expected,
                            unit_process=UnitProcess.decode(arguments.unit_process))
    if arguments.verb == "set-doc":
        doc = (LiveDoc(arguments.machine, Path(arguments.path)) if arguments.state == "live"
               else WrappedDoc(arguments.machine, Path(arguments.path)))
        return set_doc(StaffId(arguments.target), doc, expected=_expected_document(arguments))
    if arguments.verb == "defer-retire":
        return defer_retire(tuple(StaffId(value) for value in arguments.ids))
    if arguments.verb == "retire-pending":
        return retire_pending()
    if arguments.verb == "remove-retired-unit":
        request = _decode(seed_text)
        if not isinstance(request, dict):
            raise StaffRefused("invalid retired unit removal request")
        fields = cast(dict[str, object], request)
        machine, checkout, tip = fields.get("machine"), fields.get("checkout"), fields.get("tip")
        if (not isinstance(machine, str) or not isinstance(checkout, str) or "tip" not in fields
                or (tip is not None and not isinstance(tip, str))):
            raise StaffRefused("invalid retired unit removal request")
        return remove_retired_unit(StaffRow.from_json(fields.get("row")), RetiredUnitOrigin(
            machine, Path(checkout), OriginBranchAbsent() if tip is None else tip))
    if arguments.verb == "ensure":
        assert arguments.kind is not None
        # The record decoder owns the location JSON boundary and wrong-kind checks.
        value: dict[str, object] = {}
        for key, location in (("worktree", arguments.worktree), ("doc", arguments.doc)):
            if location is not None:
                machine, path, state = location
                value[key] = {"machine": machine, "path": path, "state": state}
        try:
            staff_record.validate_staff_locations(value, arguments.kind)
        except ValueError as error:
            raise StaffUnreadable(str(error)) from error
        worktree, doc = _row_locations(value)
        return ensure(arguments.kind, name=arguments.name, parent=_parent(arguments.parent),
                      worktree=worktree, doc=doc, runtime_id=arguments.runtime_id, unit_type=arguments.unit_type,
                      showrunner_log=arguments.log_binding(),
                      producer_start=_producer_start_argument(arguments.producer_start),
                      expected_owner=StaffRow.from_json(_decode(seed_text)) if arguments.expected_owner_stdin else None,
                      recover_committed=arguments.recover_committed, unit_process=UnitProcess.decode(arguments.unit_process))
    if arguments.verb == "promote-unit":
        assert arguments.parent is not None
        return change_director(StaffId(arguments.target),
                               ShowrunnerRole(arguments.name, StaffId(arguments.parent),
                                              LiveDoc(arguments.machine, Path(arguments.path)), arguments.log_binding()))
    if arguments.verb == "demote-showrunner":
        assert arguments.parent is not None
        return change_director(StaffId(arguments.target), UnitRole(arguments.name, StaffId(arguments.parent),
                               PresentWorktree(arguments.machine, Path(arguments.path)), arguments.unit_type or "direct"),
                               profile_operation=arguments.profile_id,
                               profile_children=tuple(StaffId(item) for item in arguments.profile_children.split(",") if item))
    if arguments.verb == "rename":
        return rename(StaffId(arguments.target), arguments.name, showrunner_log=arguments.log_binding())
    if arguments.verb == "add-former-name":
        return _add_former_name(StaffId(arguments.target), arguments.name)
    if arguments.verb == "move":
        return move(StaffId(arguments.target), _parent(arguments.parent))
    if arguments.verb == "remove-unit-record":
        expected = StaffRow.from_json(_decode(arguments.expected_row))
        if expected.id != arguments.target:
            raise StaffRefused("the expected unit does not match the target")
        expected_workers = None
        if arguments.expected_workers:
            decoded = _decode(arguments.expected_workers)
            if not isinstance(decoded, list):
                raise StaffRefused("expected workers must be a list")
            expected_workers = [StaffRow.from_json(item) for item in cast(list[object], decoded)]
        retire_unit(expected, expected_workers=expected_workers)
        return None
    if arguments.verb == "apply-seed":
        return apply_seed(SeedInput.from_json(_decode(seed_text)))
    if arguments.row_write and is_owner():
        require_stopped(StaffId(arguments.target))
        return _retirement_transaction(lambda rows: _retire_row(rows, StaffId(arguments.target)))
    return retire(StaffId(arguments.target))


def _owner_write(action: str, value: object) -> StaffRow | bool | str | dict[str, object]:
    if not is_owner() or not isinstance(value, dict):
        raise StaffRefused("the staff authority must write the owner evidence")
    fields = cast(dict[str, object], value)
    if action == "import-assignment-delivery":
        identity, delivery = fields.get("staff_id"), fields.get("delivery_id")
        if not isinstance(identity, str) or not isinstance(delivery, str):
            raise StaffUnreadable("invalid assignment delivery identity")
        return delivery_evidence_json(import_assignment_delivery(StaffId(identity), delivery,
                                                               read_delivery_evidence(fields.get("evidence"))))
    if action == "start-delivery":
        retention = fields.get("retention", DeliveryStartRetention.EXPIRE_UNPROVED)
        if retention not in tuple(DeliveryStartRetention):
            raise StaffUnreadable("invalid delivery start retention")
        return start_delivery(DeliveryReservation.from_json(fields), retention=DeliveryStartRetention(cast(str, retention)))
    if action == "prove-delivery":
        proof = fields.get("result")
        if proof != "accepted" and proof != "rejected":
            raise StaffUnreadable("invalid delivery proof")
        return mark_delivery_proof(DeliveryReservation.from_json(fields), cast(DeliveryProof, proof))
    if action in ("confirm-delivery", "release-delivery"):
        return _settle_delivery(DeliveryReservation.from_json(fields), accepted=action == "confirm-delivery")
    if action == "reserve-job":
        address = fields.get("caller_address")
        caller = (SessionCaller(SessionAddress.read(address)) if isinstance(address, str)
                  else StaffRow.from_json(fields.get("expected")))
        return reserve_document_job_host(caller, cast(str, fields.get("job_id")),
                                         cast(str, fields.get("digest")), cast(str, fields.get("host")),
                                         request_digest=cast(str, fields.get("request_digest", "")),
                                         plan_paths=_document_job_plan_paths(fields.get("plan_paths", ())))
    if action == "read-job-host":
        saved = document_job_host(native_id(cast(str, fields.get("caller"))), cast(str, fields.get("job_id")),
                                  cast(str, fields.get("request_digest")))
        return saved.host if isinstance(saved, DocumentJobHost) else ""
    if action in ("publish-job-reply", "read-job-reply"):
        caller = native_id(cast(str, fields.get("caller")))
        job_id = cast(str, fields.get("job_id"))
        if action == "read-job-reply":
            saved = document_job_reply(caller, job_id)
            return saved.fields() if isinstance(saved, DocumentJobReply) else "pending"
        if isinstance(startup := fields.get("startup_exit"), dict):
            proof = cast(dict[str, object], startup)
            host, digest = proof.get("host"), proof.get("brief_digest")
            if not isinstance(host, str) or not isinstance(digest, str):
                raise StaffUnreadable("invalid document job startup exit")
            source = DocumentJobHostProof(host, digest)
        else:
            source = native_id(cast(str, fields.get("native_session")))
        return publish_document_job_reply(caller, source, job_id, DocumentJobReply.read(fields.get("reply")))
    if action in ("bind-job", "publish-job", "retire-job"):
        job_id = fields.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise StaffUnreadable("invalid document job ID")
        if action == "retire-job":
            return retire_document_job(native_id(cast(str, fields.get("native_session"))), job_id)
        role = fields.get("role")
        if role not in ("designer", "reviewer"):
            raise StaffUnreadable("invalid document job role")
        expected = StaffRow.from_json(fields.get("expected"))
        if action == "publish-job":
            return publish_document_job(expected, native_id(cast(str, fields.get("native_session"))),
                cast(str, fields.get("name")), SessionHome(Path(cast(str, fields.get("home")))),
                NativeOwnerStart.decode(cast(str, fields.get("proof"))), job_id, role)
        owner = _resolve_owner(expected, expected.id)
        if not isinstance(owner, StaffOwner):
            raise StaffRefused(f"{expected.id}: no active owner proof")
        return bind_document_job(owner, job_id, role).owner.row
    expected = StaffRow.from_json(fields.get("expected"))
    if action == "fence-switch":
        return fence_switch_owner(expected, new_family=str(fields.get("new_family", "")))
    if action == "end-switch":
        return end_live_switch(expected)
    if action == "publish-switch":
        session, proof, home = (fields.get(key) for key in ("native_session", "proof", "home"))
        if not isinstance(session, str) or not isinstance(proof, str) or not isinstance(home, str) or not home:
            raise StaffRefused("incomplete switch owner proof")
        code_mode = (UnchangedCodeMode.CURRENT if "code_mode" not in fields
                     else CodeMode() if fields["code_mode"] is True else NoCodeMode())
        return publish_switch_owner(expected, native_id(session), NativeOwnerStart.decode(proof),
                                    home=SessionHome(Path(home)), code_mode=code_mode)
    if action == "record-switch":
        family, host, started_at = (fields.get(key) for key in ("family", "host", "started_at"))
        if (not isinstance(family, str) or family not in ("claude", "codex") or not isinstance(host, str)
                or not isinstance(started_at, str)):
            raise StaffRefused("incomplete native owner proof")
        return record_switch_source(expected, family, host, started_at=datetime.fromisoformat(started_at))
    if action == "publish":
        family, host, session, started_at = (fields.get(key) for key in ("family", "host", "native_session", "started_at"))
        if (not isinstance(family, str) or family not in ("claude", "codex") or not isinstance(host, str)
                or not isinstance(session, str) or not isinstance(started_at, str)):
            raise StaffRefused("incomplete native owner proof")
        return publish_owner(expected, native_id(session), family, host, started_at=datetime.fromisoformat(started_at),
                             unit_process=UnitProcess.decode(fields.get("unit_process", "")))
    owner = _resolve_owner(expected, expected.id)
    if not isinstance(owner, StaffOwner):
        raise StaffRefused(f"{expected.id}: no active owner proof")
    result = reserve_delivery(owner, cast(str, fields["delivery_id"]))
    if isinstance(result, DeliveryPending):
        return result.reservation.to_json()
    if isinstance(result, DeliveryRecorded):
        return "recorded"
    return result.to_json()


def _profile_owner_command(action: str, request: object) -> object:
    if not is_owner():
        raise StaffRefused("the staff owner must handle the profile operation")
    args: str | tuple[object, ...] = (tuple(cast(list[object], request)) if isinstance(request, list)
                                    else request if isinstance(request, str) else ())
    match action, args:
        case "pending-conversion", str() as identity:
            receipt = _pending_conversion(StaffId(identity))
            return _decode(receipt.encode()) if receipt is not None else None
        case "pending-rename" | "recover-rename", [str() as old, str() as new]:
            row = _find_profile_rename(old, new, recover=action == "recover-rename")
            return row.to_json() if row is not None else None
        case "read-fence", [keys, str() as identity, str() as selector, str() as operation] if isinstance(keys, list):
            return pending_profile_owner(cast(list[str], keys), StaffId(identity), selector, operation=operation)
        case "read-fence", [keys, str() as identity, str() as selector, str() as operation, True] if isinstance(keys, list):
            return pending_profile_owner(cast(list[str], keys), StaffId(identity), selector, operation=operation,
                                         test_destination_only=True)
        case "recover-transfer", [str() as giving, str() as unit, str() as receiving]:
            saved = recover_profile_transfer(StaffId(giving), unit, StaffId(receiving))
            return saved.encode() if saved is not None else None
        case "transfer-delivery", [str() as operation, str() as state]:
            record_profile_transfer_delivery(operation, ProfileNoticeState(state))
            return None
        case "restore-directors", [str() as operation, source, children, bool() as validate_only] if isinstance(children, list):
            row = restore_profile_directors(operation, StaffRow.from_json(source),
                                            tuple(StaffId(item) for item in cast(list[str], children)),
                                            validate_only=validate_only)
            return row.to_json()
        case _:
            raise StaffRefused("invalid profile operation request")


def _main(arguments: _Arguments) -> int:
    from scripts.lib import ssh_text

    if arguments.verb == "request-unread":
        if not _valid_id(arguments.target):
            raise StaffRefused("Invalid staff ID for unread messages.")
        _pause_storage().request_unread_delivery(StaffId(arguments.target), native_id(arguments.previous))
        print(json.dumps(True))
        return 0
    if arguments.verb == "unit-process-proof":
        from scripts.agents import remote

        process = UnitProcess.decode(arguments.unit_process)
        if process is None or not same_worktree_host(remote.local_machine(), arguments.machine):
            raise StaffRefused("the unit process proof requires its local host")
        process.require_here()
        print(json.dumps(True))
        return 0
    if arguments.verb == "profile-operation":
        print(json.dumps(_profile_owner_command(arguments.profile_action, _decode(sys.stdin.read()))))
        return 0
    if arguments.verb == "owner-write":
        changed = _owner_write(arguments.value, _decode(sys.stdin.read()))
        print(json.dumps(changed.to_json() if isinstance(changed, StaffRow) else changed, sort_keys=True))
        return 0
    if arguments.verb == "publication-unmanaged":
        from scripts.agents import remote

        machine = arguments.publication_request
        if not same_worktree_host(remote.local_machine(), machine):
            raise StaffRefused("the staff publication check was sent to the wrong host")
        paths = _decode_publication_paths(machine, _decode(arguments.publication_purpose))
        if _names_for_paths(_publication_files(), paths):
            raise StaffRefused("staff publication requires a verified reservation on each checkout host")
        print(json.dumps("unmanaged"))
        return 0
    if arguments.verb in ("publication-proof", "cancel-publication"):
        from scripts.agents import remote

        request = PeerStaffPublication.decode(arguments.publication_request)
        if arguments.verb == "publication-proof" and not same_worktree_host(remote.local_machine(), request.machine):
            raise StaffRefused("the staff publication proof was sent to the wrong host")
        if arguments.verb == "cancel-publication" and not is_owner():
            raise StaffRefused("the staff owner must cancel a publication")
        publication = _staff_publication_proof(request, arguments.publication_purpose)
        if arguments.verb == "cancel-publication":
            _cancel_publication(publication)
        print(json.dumps(str(publication.operation)))
        return 0
    if arguments.verb == "retirement-cleanup":
        if not is_owner():
            raise StaffRefused("the staff owner must write the retirement cleanup receipt")
        if arguments.cleanup_action in ("confirm-copy", "finish-copy"):
            try:
                request = RetiredCopyCleanupRequest(StaffId(arguments.target), arguments.cleanup_token,
                                                    arguments.cleanup_machine)
            except ValueError as error:
                raise StaffRefused(str(error)) from error
            state = (confirm_retired_copy_cleanup(request) if arguments.cleanup_action == "confirm-copy"
                     else finish_retired_copy_cleanup(request))
            print(json.dumps(state.value))
            return 0
        if arguments.cleanup_action in ("remove", "remove-showrunner"):
            raw = _decode(sys.stdin.read())
            if not isinstance(raw, dict):
                raise StaffRefused("invalid retirement cleanup request")
            fields = cast(dict[str, object], raw)
            member_key = "unit" if arguments.cleanup_action == "remove" else "showrunner"
            member = StaffRow.from_json(fields.get(member_key))
            workers = fields.get("workers")
            if member.id != arguments.target or not isinstance(workers, list):
                raise StaffRefused(f"the retirement cleanup request does not match the {member_key}")
            expected_workers = [StaffRow.from_json(worker) for worker in cast(list[object], workers)]
            if arguments.cleanup_action == "remove-showrunner":
                remove_showrunner_for_retirement(member, expected_workers, arguments.cleanup_token)
            else:
                claim = fields.get("claim_path")
                if claim is not None and (not isinstance(claim, str) or not Path(claim).is_absolute()):
                    raise StaffRefused("invalid retirement checkout path")
                remove_unit_for_retirement(member, StaffRow.from_json(fields.get("parent")),
                    expected_workers, arguments.cleanup_token, claim_path=Path(claim) if isinstance(claim, str) else None)
        else:
            finish_unit_retirement(StaffId(arguments.target), arguments.cleanup_token,
                                   restart_members=[StaffId(member) for member in arguments.restart_member or ()])
        print("null")
        return 0
    if arguments.verb == "move-duty":
        if not is_owner():
            raise StaffRefused("the staff authority must move the duty")
        print(json.dumps(move_duty(Duty(arguments.target), arguments.duty_recipient,
                                  expected_holder=arguments.duty_holder)))
        return 0
    if arguments.verb == "settle-priority-request":
        key = PriorityRequestKey.read(sys.stdin.read())
        command: ApplyPriorityRequest | RefuseUnappliedPriority = RefuseUnappliedPriority.REQUEST
        if arguments.producer or arguments.number:
            if not (_valid_id(arguments.producer) and arguments.number.isascii() and arguments.number.isdecimal()):
                raise StaffRefused("enter a producer and a List item number")
            command = ApplyPriorityRequest(StaffId(arguments.producer), TopItem(int(arguments.number)),
                                           keep_revision=arguments.keep_revision)
        print(json.dumps(settle_priority_request(key, command)))
        return 0
    if arguments.verb == "worktree-write-lock-status":
        if not is_owner():
            raise StaffRefused("the staff owner must check the worktree write lock")
        status = _probe_worktree_write(check_operation=True)
        lock_result = ({"state": "held", "lock": str(status.lock)} if isinstance(status, StaffWorktreeWriteLockHeld)
                       else {"state": "available"})
        print(json.dumps(lock_result))
        return 0
    if arguments.verb == "verify-doc-change":
        from scripts.agents import remote

        previous = _expected_document(arguments)
        if not isinstance(previous, (LiveDoc, WrappedDoc)) or previous.machine != remote.local_machine():
            raise StaffRefused("verify the change on the document machine")
        destination = (DOC_UNFILLED if arguments.state == "unfilled" else
                       LiveDoc(arguments.machine, Path(arguments.path)) if arguments.state == "live" else
                       WrappedDoc(arguments.machine, Path(arguments.path)))
        _verify_document_change(StaffId(arguments.target), previous, destination, arguments.conditional)
        print("null")
        return 0
    if arguments.verb == "producer-creation":
        action = arguments.creation_action
        creation = producer_creation_registry("read" if action == "read-named" else action,
                                              arguments.name, arguments.marker)
        payload: str | dict[str, str] = ""
        if not isinstance(creation, Enum):
            payload = creation.marker if action == "read" else creation.to_json()
        print(json.dumps(payload))
        return 0
    if arguments.verb == "move":
        if arguments.destination is not None:
            if arguments.parent is not None:
                raise StaffRefused("move takes a showrunner production_name or --parent, not both")
            move_command = cast(_MoveCommand, import_module("scripts.production.staff_move").cli_move)
            return move_command(arguments.target, arguments.destination, json_output=arguments.json)
        if arguments.parent is None:
            raise StaffRefused("move needs <showrunner production_name>/<unit> <new showrunner production_name>")
    if arguments.verb == "show":
        if arguments.live:
            if not arguments.json or arguments.snapshot or arguments.kind or arguments.under:
                raise StaffRefused("live staff requires show --json --live without filters")
            live_command = cast(Callable[[], int], import_module("scripts.production.staff_sources").cli_live)
            return live_command()
        if arguments.snapshot:
            record = snapshot().encode()
            print(ssh_text.pack(record) if arguments.gzip else record)
            return 0
        rows = _all_rows()
        paths = _paths(rows)
        parent = None
        if arguments.under is not None:
            member = _lookup(rows, arguments.under)
            if member is None:
                raise StaffNotFound(StaffId(arguments.under))
            parent = member.id
        selected = sorted((row for row in rows if (arguments.kind is None or row.kind == arguments.kind)
                           and (parent is None or row.parent == ReportsTo(parent))),
                          key=lambda row: (paths[row.id], row.id))
        if arguments.json:
            print(json.dumps([row.to_json() for row in selected], sort_keys=True))
        else:
            for row in selected:
                _print_row(row, paths[row.id])
        return 0
    if arguments.verb == "get":
        rows = _all_rows()
        row = _lookup(rows, arguments.target)
        if row is None:
            raise StaffNotFound(StaffId(arguments.target))
        if arguments.json:
            print(json.dumps(row.to_json(), sort_keys=True))
        else:
            _print_row(row, _paths(rows)[row.id])
        return 0
    if arguments.verb == "retire" and (arguments.row_write or arguments.worker_row):
        row = by_id(StaffId(arguments.target))
        if arguments.row_write and row is not None and base_kind(row.kind) != "worker":
            raise StaffRefused("row writes are for worker admission and retirement")
        if arguments.worker_row:
            arguments.row_write = row is None or base_kind(row.kind) == "worker"
    if arguments.row_write and not (arguments.verb in ("retire", "ensure-worker", "update-current-session") or
                                    arguments.verb == "ensure" and arguments.kind in ("worker", "test_worker")):
        raise StaffRefused("row writes are for worker admission and retirement")
    seed_text = (sys.stdin.read() if arguments.expected_owner_stdin
                 or arguments.verb in ("apply-seed", "remove-retired-unit") else "")
    use_operation = is_owner() and not arguments.row_write and arguments.verb not in (
        "set-worker-role", "set-home", "set-run", "clear-run", "transfer-producer", "remove-retired-unit",
        "set-hold", "begin-resume", "finish-resume", "record-start")
    peer = PeerStaffPublication.decode(arguments.publication) if arguments.publication else ORDINARY_STAFF_WRITE
    token = _peer_staff_publication.set(peer)
    try:
        with operation() if use_operation else nullcontext():
            result = _mutate(arguments, seed_text)
    finally:
        _peer_staff_publication.reset(token)
    if isinstance(result, (RetiredUnitRemoved, RetiredUnitAlreadyAbsent, RetiredUnitRemovalRefused)):
        if arguments.json:
            print(json.dumps(result.to_json()))
        return 0
    if isinstance(result, tuple):
        print(json.dumps(result))
        return 0
    if isinstance(result, StaffSnapshot):
        if arguments.json:
            print(json.dumps({"rows": [row.to_json() for row in result.rows],
                              "schema": result.schema, "pending_retire": list(result.pending_retire)}, sort_keys=True))
        else:
            paths = _paths(list(result.rows))
            for row in sorted(result.rows, key=lambda row: paths[row.id]):
                _print_row(row, paths[row.id])
        return 0
    if arguments.json:
        print(json.dumps(None if result is None else result.to_json(), sort_keys=True))
    elif result is not None:
        print(f"{result.id}  {result.kind:<10}  {result.name}")
    return 0


def cli_result(action: Callable[[], int]) -> int:
    """The one exception-to-exit-code mapping for staff commands."""
    from scripts.agents import worker_lifecycle

    try:
        return action()
    except StaffNotFound as error:
        print(str(error), file=sys.stderr)
        return 1
    except (StaffRefused, StaffUnreadable, worker_lifecycle.OperationDeadlineExpired) as error:
        # The transport distinguishes the two errors that share exit code 2.
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    arguments = _Arguments()
    _ = _parser().parse_args(argv, namespace=arguments)
    return cli_result(lambda: _main(arguments))
