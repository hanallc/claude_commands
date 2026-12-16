"""Start, observe, and close staff workers through proved native panes."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.direct import pass_record as pass_recorder

import argparse
import errno
import fcntl
import hashlib
import io
import json
import shlex
import os
import re
from pathlib import Path
import subprocess
import sys
import time
from threading import Event
from collections.abc import Callable, Generator, Hashable, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum, IntEnum
from functools import cache, partial
from importlib import import_module
from typing import TYPE_CHECKING, NamedTuple, Protocol, Literal, cast, final

from scripts.accounts import moves, role_map, session_state
from scripts.herdr import herdr, pane_launch
from scripts.herdr import herdr_types
from scripts.lib import conf, file_lock, models_registry, nix_env, operation_deadline, registry_rows, unit_runs
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.lib.transcripts import uncompressed_path
from scripts.whoami import note_file, quota_state
from scripts.production import development_roles, hold_registry, session_staff, staff, worker_admission
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.production_doc import EnrolledPaths, ProductionPathsError, resolve_production_paths
from scripts.production.staff import serving_merge_unit
from scripts.agents import detached_run_process, member_launch, pane_record, shutdown_record, worker_lifecycle
from scripts.agents.codex_trust import trust_config
from scripts.direct import phase_reservation, progress_history, recorder_state
from scripts.usage import rollouts

if TYPE_CHECKING:
    from scripts.accounts import accounts

StaffId = staff.StaffId
WorkerName = staff.WorkerName
WorkerRole = staff.WorkerRole

WORKER_SANDBOX = "danger-full-access"
READ_ONLY_SANDBOX = "read-only"
REVIEW_ROLES: frozenset[WorkerRole] = frozenset({"review", "astra-reviewer"})
CLAUDE_REVIEW_TOOLS = "Read,Grep,Glob"
CLAUDE_REVIEW_MCP = '{"mcpServers":{}}'
CLAUDE_REVIEW_ARGUMENTS = ("--tools", CLAUDE_REVIEW_TOOLS, "--mcp-config", CLAUDE_REVIEW_MCP, "--strict-mcp-config")
CLAUDE_DESIGN_ARGUMENTS = ("--tools", "Read,Grep,Glob,Edit,Write", "--mcp-config", CLAUDE_REVIEW_MCP, "--strict-mcp-config")
DESIGN_ID_ENV = "HELD_DESIGN_ID"
DESIGN_ROLE_ENV = "HELD_DESIGN_ROLE"
DESIGN_GENERATION_ENV = "DESIGN_BINDING_GENERATION"


class OrdinaryWorkerOwner(Enum):
    LEGACY_OR_UNIT = "the worker uses the existing unit or legacy policy"


def enrolled_worker_owner(owner: staff.StaffRow) -> EnrolledPaths | OrdinaryWorkerOwner:
    if base_kind(owner.kind) == "showrunner" and isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc)):
        paths = resolve_production_paths(owner.doc.path)
        if isinstance(paths, EnrolledPaths):
            return paths
    return OrdinaryWorkerOwner.LEGACY_OR_UNIT


def worker_directory(record: staff.StaffSnapshot, reference: StaffId) -> Path:
    row = record.by_id(reference)
    owner = record.parent_of(row) if row is not None and base_kind(row.kind) == "worker" else row
    if owner is not None:
        paths = enrolled_worker_owner(owner)
        if isinstance(paths, EnrolledPaths):
            return paths.main
    return session_staff.worker_directory(record, reference)


def review_role_refusal(owner: staff.StaffRow, role: WorkerRole | WorkerRoleUnavailable) -> AdmissionRefused | None:
    if isinstance(role, str) and role in REVIEW_ROLES:
        return None
    merge = serving_merge_unit(owner.id)
    route = f"unit {merge.name}" if merge is not None else "a unit with the assigned work"
    return AdmissionRefused(f"{owner.name}: only review and astra-reviewer can run here. Send write work to {route}.")


def review_run_refusal(owner: staff.StaffRow, run: Path, paths: EnrolledPaths, *artifacts: Path) -> AdmissionRefused | None:
    root = run.absolute()
    if not isinstance(owner.run, staff.OpenRun) or root != owner.run.path.absolute():
        return AdmissionRefused("showrunner reviews require the owner's recorded run directory")
    return review_artifact_refusal(root, paths, *artifacts)


def review_artifact_refusal(run: Path, paths: EnrolledPaths, *artifacts: Path) -> AdmissionRefused | None:
    root = run.absolute()
    if ".." in root.parts or root.resolve() != root or not root.is_dir():
        return AdmissionRefused("showrunner reviews require the owner's recorded run directory")
    if any(root.is_relative_to(tree) or tree.is_relative_to(root) for tree in (paths.main, paths.integration)):
        return AdmissionRefused("the showrunner run directory overlaps a checkout")
    for artifact in artifacts:
        path = artifact.absolute()
        if ".." in path.parts or not path.is_relative_to(root):
            return AdmissionRefused("showrunner review orders and replies must stay in the run directory")
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
            return AdmissionRefused(f"{path}: showrunner review paths cannot contain symbolic links")
    return None


@dataclass(frozen=True)
class DispatchRun:
    directory: Path


@dataclass(frozen=True)
class StaffWorker:
    parent: StaffId
    name: WorkerName
    role: WorkerRole
    dispatch_run: DispatchRun


@dataclass(frozen=True)
class ReplyToCaller:
    """Send the answer to the caller with the message command."""


@dataclass(frozen=True)
class TranscriptReply:
    """Read the answer from the consultation transcript."""


REPLY_TO_CALLER = ReplyToCaller()


@dataclass(frozen=True)
class ConsultationPane:
    label: str
    cwd: Path
    question: str = ""
    delivery: ReplyToCaller | TranscriptReply = REPLY_TO_CALLER


class HolderRun(Enum):
    CURRENT = "holder's run"


@dataclass(frozen=True)
class DurableDesignRole:
    parent: StaffId
    name: WorkerName
    role: WorkerRole
    dispatch_run: DispatchRun | HolderRun = HolderRun.CURRENT
    claim: staff.DesignWorkerClaim | staff.NoDesignWorkerClaim = staff.NO_DESIGN_WORKER_CLAIM


PaneTarget = StaffWorker | ConsultationPane | DurableDesignRole

CLAIMED_WORKING_DIR_ENV = "UNIT_CLAIMED_WORKING_DIR"


def dispatch_run_fields(parent: StaffId, run: Path, *,
                        record: staff.StaffSnapshot) -> dict[str, object] | AdmissionRefused:
    owner = record.by_id(parent)
    if owner is None or base_kind(owner.kind) not in ("unit", "showrunner"):
        return AdmissionRefused("only a unit or showrunner can admit a worker")
    try:
        fields = unit_runs.read_run_fields(run)
        _ = pass_recorder.resolve_run_owner(run, fields, record)
    except (OSError, ValueError, staff.StaffUnreadable) as error:
        return AdmissionRefused(str(error))
    if fields.get(unit_runs.OWNER_FIELD) != parent:
        return AdmissionRefused(f"{run}: the run is not owned by {parent}")
    return fields


def _lock_dispatch_run(owner: staff.StaffRow, run: Path,
                       paths: EnrolledPaths | OrdinaryWorkerOwner,
                       recorder_lock: ExitStack) -> dict[str, object] | AdmissionRefused:
    try:
        path = pass_recorder.recorder_lock_path(run)
        if isinstance(paths, EnrolledPaths):
            worker = cast(progress_history.RunArtifactFactory, cast(object, import_module("scripts.production.worker")))
            recorder = recorder_lock.enter_context(worker.CompletionArtifacts(owner, run).append(path))
        else:
            recorder = recorder_lock.enter_context(path.open("a+", encoding="utf-8"))
        # Keep the worker lock. Finish-run checks it without waiting.
        fcntl.flock(recorder.fileno(), fcntl.LOCK_SH)
        fields = dispatch_run_fields(owner.id, run, record=staff.snapshot())
    except (OSError, ValueError, staff.StaffUnreadable) as error:
        return AdmissionRefused(str(error))
    if not isinstance(fields, AdmissionRefused) and unit_runs.terminal_run(fields):
        return AdmissionRefused(f"{run}: the run has ended dispatch admission")
    return fields


@dataclass(frozen=True)
class CreatedWorkerPane:
    """This start created the pane with this terminal."""

    terminal: str


@dataclass(frozen=True)
class NoCreatedWorkerPane:
    """This start owns no new pane."""


NO_CREATED_WORKER_PANE = NoCreatedWorkerPane()


@dataclass(frozen=True)
class OpenWorker:
    row: staff.StaffRow
    pane: str
    terminal: str
    status: herdr.AgentStatus
    created_pane: CreatedWorkerPane | NoCreatedWorkerPane = field(default=NO_CREATED_WORKER_PANE, compare=False)


@dataclass(frozen=True)
class StoppedWorker:
    row: staff.StaffRow
    pane: str
    terminal: str


@dataclass(frozen=True)
class ClosedWorker:
    row: staff.StaffRow


@dataclass(frozen=True)
class UncertainWorker:
    row: staff.StaffRow
    reason: str


@dataclass(frozen=True)
class ProcessUnknownWorker:
    row: staff.StaffRow
    pane: str
    terminal: str
    reason: str
    created_pane: CreatedWorkerPane | NoCreatedWorkerPane = field(default=NO_CREATED_WORKER_PANE, compare=False)


@dataclass(frozen=True)
class AdmissionRefused:
    reason: str


@dataclass(frozen=True)
class IncompleteStart:
    row: staff.StaffRow
    pane: str
    reason: str
    created_pane: CreatedWorkerPane | NoCreatedWorkerPane = field(default=NO_CREATED_WORKER_PANE, compare=False)


class UnpublishedCleanup(Enum):
    NOT_STARTED = "pane {pane} retained; this call did not start it"
    PANE_CLOSED = "pane {pane} closed"
    PANE_CLOSE_FAILED = "pane {pane} close failed"
    AGENT_STOPPED = "agent stopped; existing pane {pane} retained at its shell"
    AGENT_STOP_FAILED = "agent stop failed; existing pane {pane} retained"


@dataclass(frozen=True)
class UnpublishedWorker:
    pane: str
    cause: str
    cleanup: UnpublishedCleanup = UnpublishedCleanup.NOT_STARTED


@dataclass(frozen=True)
class DestinationAfterSourceRelease:
    """Select the switch destination after the source pane closes."""


class StartRefusal(Enum):
    UNKNOWN_ROLE = "unknown role"
    ROLE_UNAVAILABLE = "dispatch role unavailable"
    INVALID_ROLE_CONFIGURATION = "invalid role configuration"
    BUSY_ROLE_CHANGE = "role change blocked by active work"
    ACCOUNT_UNAVAILABLE = "account unavailable"
    PANE_NOT_AT_SHELL = "start requires a stopped pane"


@dataclass(frozen=True)
class StartRefused:
    reason: StartRefusal
    detail: str


WorkerPane = OpenWorker | StoppedWorker | ClosedWorker | ProcessUnknownWorker | UncertainWorker
WorkerStart = OpenWorker | IncompleteStart | AdmissionRefused | UnpublishedWorker | ProcessUnknownWorker | UncertainWorker | StartRefused


@dataclass(frozen=True)
class Closed:
    """The requested close is complete."""


@dataclass(frozen=True)
class CloseAllowed:
    """The close checks permit closure; the pane remains open."""


class CloseCompletedPane(Enum):
    CLOSE = "close the completed pane"


class KeepCompletedPane(Enum):
    KEEP = "refresh the saved reply for an explicit retry"


@dataclass(frozen=True)
class ReuseCompletedPane:
    held_role: str


class CompletionRecovery(Enum):
    NO_PENDING_NOTICE = "no pending completion notice"
    RECOVERED = "completion recovery finished"
    PENDING_CLOSE = "completion has pending pane cleanup"
    WAITING_ON_RUNS = "the completion waits for a detached run"
    WAITING_ON_REPLY = "a detached run result awaits a matching DONE"
    WAITING_ON_REAP = "reap must record the run result"


@dataclass(frozen=True)
class Kept:
    reason: str | CompletionRecovery

    @property
    def blocker(self) -> str:
        return self.reason if isinstance(self.reason, str) else self.reason.value


@dataclass(frozen=True)
class WorkerRoleUnavailable:
    reason: str


class ExitCode(IntEnum):
    OK = 0
    REFUSED = 2
    NO_DONE = 3
    BLOCKED = 4
    STALLED = 5
    BUSY = 6
    KEPT = 7
    UNCERTAIN = 8


class ConfiguredWorkerAccount(Enum):
    CURRENT = "configured account"


@dataclass(frozen=True)
class DestinationWorkerAccount:
    label: str


class WorkerLockAtUse(Enum):
    ACQUIRE = "acquire the worker lock"


def _worker_lock_path(key: str) -> Path:
    return staff.record_path().parent / "locks" / f"{key}.lock"


def _worker_name_lock_path(parent: StaffId, name: str) -> Path:
    return _worker_lock_path(f"{parent}-{name}")


@contextmanager
def worker_id_lock(identity: StaffId, *, blocking: bool = False,
                   deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> Generator[None]:
    """Hold the same worker lock across renames."""
    path = _worker_lock_path(identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        if deadline == worker_lifecycle.NO_LOCK_DEADLINE:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        else:
            try:
                worker_lifecycle.acquire_flock(handle, deadline=deadline)
            except worker_lifecycle.OperationDeadlineExpired as error:
                raise BlockingIOError(errno.EAGAIN, "dispatch lock is held") from error
        yield


@final
class WorkerLockHold:
    """Hold the worker's fixed-id lock through startup and dispatch."""

    def __init__(self, parent: StaffId, name: WorkerName, operations: ExitStack, after_unlock: ExitStack, *,
                 blocking: bool) -> None:
        self.parent = parent
        self.name = name
        self._operations = operations
        self._after_unlock = after_unlock
        self._deferred: set[Hashable] = set()
        self._held: set[StaffId] = set()
        self._blocking = blocking
        self.active = True

    def bind(self, row: staff.StaffRow, *, deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
        """Acquire the fixed-id lock before creation serialization ends."""
        if self.owns(row):
            return
        if (not self.active or self.bound or base_kind(row.kind) != "worker"
                or not row.reports_to(self.parent) or row.name != self.name.value):
            raise ValueError("worker lock does not own this worker")
        self._operations.enter_context(worker_id_lock(row.id, blocking=self._blocking, deadline=deadline))
        self._held.add(row.id)

    @property
    def bound(self) -> bool:
        return bool(self._held)

    def owns(self, row: staff.StaffRow) -> bool:
        return self.active and row.id in self._held and base_kind(row.kind) == "worker" and row.reports_to(self.parent)


    def defer_until_unlock(self, key: Hashable, action: Callable[[], None]) -> None:
        """Run one action per key after this context releases both locks."""
        if not self.active:
            raise ValueError("the worker lock is no longer active")
        if key not in self._deferred:
            self._deferred.add(key)
            _ = self._after_unlock.callback(action)


@contextmanager
def worker_lock(parent: StaffId, name: WorkerName, *, blocking: bool = False,
                deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> Generator[WorkerLockHold | Kept]:
    """Hold the name lock and the fixed-id lock through startup and dispatch.

    A deadline limits the wait for both locks.
    """
    with ExitStack() as after_unlock, ExitStack() as operations:
        record = staff.snapshot()
        row = worker_admission.find_worker(record, parent, name.value)
        path = _worker_name_lock_path(parent, name.value)
        path.parent.mkdir(parents=True, exist_ok=True)
        creation = operations.enter_context(path.open("a"))
        try:
            if deadline == worker_lifecycle.NO_LOCK_DEADLINE:
                fcntl.flock(creation, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            else:
                worker_lifecycle.acquire_flock(creation, deadline=deadline)
        except (BlockingIOError, worker_lifecycle.OperationDeadlineExpired):
            yield Kept("worker creation lock is held" if row is None else "dispatch lock is held")
            return
        if row is None:
            row = worker_admission.find_worker(staff.snapshot(), parent, name.value)
        hold = WorkerLockHold(parent, name, operations, after_unlock, blocking=blocking)
        try:
            if row is not None:
                hold.bind(row, deadline=deadline)
        except BlockingIOError:
            yield Kept("dispatch lock is held")
            return
        try:
            yield hold
        finally:
            hold.active = False


class UseRolePolicy(Enum):
    CURRENT = "resolve the role policy"


class ToolAccess(Enum):
    ROLE_DEFAULT = "use the role's tools"
    SHOWRUNNER_REVIEW = "permit Claude read tools only"
    BOUND_DESIGN = "permit edits to the bound plan files"
    DOCUMENT_REVIEW = "permit access to review inputs"


@dataclass(frozen=True)
class LaunchPolicy:
    settings: models_registry.LaunchSettings
    sandbox: str
    permission: str
    compact_window: tuple[str, ...] = ()
    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration = (
        models_registry.FreshLaunchConfiguration())
    tools: ToolAccess = ToolAccess.ROLE_DEFAULT


@dataclass(frozen=True)
class CheckedRolePolicy:
    """The launch policy that passed the check for this worker role."""

    role: WorkerRole
    launch: LaunchPolicy


WORKER_LAUNCH_BINDING_ENV = "STAFF_WORKER_LAUNCH_BINDING"


@dataclass(frozen=True)
class WorkerLaunchBinding:
    parent: StaffId
    name: WorkerName
    role: WorkerRole
    slot: worker_admission.ExistingWorkerSlot | worker_admission.NewWorkerSlot
    policy: LaunchPolicy
    configuration: models_registry.LaunchModelConfiguration
    configured: member_launch.ConfiguredLaunch

    def receipt(self) -> str:
        worker_id = self.slot.row.id if isinstance(self.slot, worker_admission.ExistingWorkerSlot) else ""
        return json.dumps((self.parent, self.name.value, self.role, worker_id, self.configuration.revision,
                           self.configured.account.label, self.policy.settings))

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        return self.configuration.environment(environment) | {WORKER_LAUNCH_BINDING_ENV: self.receipt()}

    def matches(self, row: staff.StaffRow | None) -> bool:
        if isinstance(self.slot, worker_admission.NewWorkerSlot):
            return row is None
        return row == self.slot.row

    def hold(self) -> hold_registry.Hold | None:
        return hold_registry.blocking(self.policy.settings.kind, self.configured.account.label,
                                      datetime.now(timezone.utc))


class BaseWorkerLaunch(Enum):
    CURRENT = "use the base worker launch"
    LEGACY = "use the legacy worker launch"


_checked_resume_policies: ContextVar[Mapping[StaffId, CheckedRolePolicy]] = ContextVar("checked_resume_policies")


@contextmanager
def use_checked_resume_policies(policies: Mapping[StaffId, CheckedRolePolicy]) -> Generator[None]:
    """Keep the checked launch policy for each native conversation."""
    token = _checked_resume_policies.set(policies)
    try:
        yield
    finally:
        _checked_resume_policies.reset(token)


@dataclass(frozen=True)
class PaneEvidence:
    panes: list[dict[str, object]]
    scan: herdr.RowPaneScan
    states: list[WorkerPane]
    layout_terminals: frozenset[str]
    parent_tabs: frozenset[str]


@dataclass(frozen=True)
class SelectedWorkers:
    """Judge only these workers from one complete pane read."""

    names: frozenset[str]


@dataclass(frozen=True)
class SelectedWorkerRows:
    """Judge these fixed rows and retain incomplete absence evidence."""

    ids: frozenset[StaffId]


class AllWorkers(Enum):
    CURRENT = "all workers"


@dataclass(frozen=True)
class LaunchRecords:
    entries: dict[str, pane_launch.PaneLaunch]


@dataclass(frozen=True)
class LaunchRecordsUnavailable:
    reason: str


@dataclass(frozen=True)
class PaneRead:
    panes: list[dict[str, object]]
    scan: herdr.RowPaneScan
    statuses: dict[str, herdr.AgentStatus]
    launches: LaunchRecords | LaunchRecordsUnavailable
    launch_owners: dict[str, StaffId]


@dataclass(frozen=True)
class PaneReadUnavailable:
    reason: str


def _client() -> herdr.Herdr:
    return herdr.Herdr(herdr.shared_session())


def _text(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""


_DEFER_WORKER_ANOMALIES: ContextVar[bool] = ContextVar("_DEFER_WORKER_ANOMALIES", default=False)


@contextmanager
def defer_worker_anomalies() -> Generator[None]:
    """Let the caller report the reason from the returned worker state."""
    token = _DEFER_WORKER_ANOMALIES.set(True)
    try:
        yield
    finally:
        _DEFER_WORKER_ANOMALIES.reset(token)


def _uncertain(row: staff.StaffRow, reason: str) -> UncertainWorker:
    if not _DEFER_WORKER_ANOMALIES.get():
        print(f"anomaly: {row.name}: {' '.join(reason.splitlines())}; correct the evidence and retry", file=sys.stderr)
    return UncertainWorker(row, reason)


def _worker_reuse_reason(pane: herdr.UnknownPane) -> str:
    if pane.codex_identity_pending:
        return f"{pane.pane}: {herdr.PaneSessionsStarting.CODEX_IDENTITY.value}"
    return pane.reason


def agent_name(owner: staff.StaffRow, name: str) -> str:
    """Use the owner name to distinguish workers on the shared server."""
    prefix = f"{owner.name}-"
    return name if name.startswith(prefix) else prefix + name


def rename_workers(owner: staff.StaffRow, client: herdr.Herdr) -> None:
    """Rename worker panes before the owner name changes."""
    record = staff.snapshot()
    if not record.children(owner.id, "worker"):
        return
    for observed in _evidence(owner.id, record, client).states:
        if isinstance(observed, (OpenWorker, StoppedWorker)):
            name = agent_name(owner, observed.row.name)
            if isinstance(observed, OpenWorker):
                _ = client.run("agent", "rename", observed.pane, name)
            _ = client.retitle(observed.pane, name, tab=False)


def agent_inventory(client: herdr.Herdr) -> list[herdr.AgentOccupant]:
    """Read agent status for worker and freestanding displays."""
    return client.agents()


def _stop_row(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
    stop = cast(Callable[..., bool], import_module("scripts.agents.restart").stop_row)
    return stop(row, client, deadline=deadline)


def _read_panes(record: staff.StaffSnapshot, client: herdr.Herdr) -> PaneRead | PaneReadUnavailable:
    try:
        panes = [dict(pane) for pane in client.panes()]
        scan = client.scan_row_panes(record, panes)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        return PaneReadUnavailable(str(error))
    launches: LaunchRecords | LaunchRecordsUnavailable
    try:
        launches = LaunchRecords(pane_launch.read_valid_entries(
            pane_launch.record_directory() / f"{client.session}.json", record=record))
    except (OSError, ValueError) as error:
        launches = LaunchRecordsUnavailable(f"launch records are unavailable: {error}")
    try:
        statuses = {agent["pane_id"]: agent["agent_status"] for agent in agent_inventory(client)}
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        statuses = {}
    # The staff owner of each launched pane, read once for all parents.
    launch_owners = ({pane: reference.id for pane, entry in launches.entries.items()
                      if isinstance(reference := pane_launch.launch_reference(entry, record), pane_launch.StaffLaunchReference)}
                     if isinstance(launches, LaunchRecords) else {})
    return PaneRead(panes, scan, statuses, launches, launch_owners)


def _parent_evidence(parent: StaffId, record: staff.StaffSnapshot,
                     read: PaneRead | PaneReadUnavailable, client: herdr.Herdr, *,
                     selection: SelectedWorkers | SelectedWorkerRows | AllWorkers = AllWorkers.CURRENT) -> PaneEvidence:
    workers = record.children(parent, "worker")
    selected = [row for row in workers if isinstance(selection, AllWorkers)
                or isinstance(selection, SelectedWorkers) and row.name in selection.names
                or isinstance(selection, SelectedWorkerRows) and row.id in selection.ids]
    if isinstance(read, PaneReadUnavailable):
        return PaneEvidence([], herdr.RowPaneScan({}, []), [_uncertain(row, read.reason) for row in selected],
                            frozenset(), frozenset())
    panes, scan, statuses, launch_owners = read.panes, read.scan, read.statuses, read.launch_owners
    parent_panes = scan.found.get(parent, []) + [pane for pane in panes
        if launch_owners.get(_text(pane, "pane_id")) == parent
        and not any(pane in found for owner, found in scan.found.items() if owner != parent)]
    parent_tabs = {_text(pane, "tab_id") for pane in parent_panes} - {""}
    blocking = [item for item in scan.unknown if item.tab in parent_tabs]
    incomplete = any(not (item.starting or item.changing) for item in blocking)
    # Only a worker that launched a pane in a parent tab can recover one.
    launched_here = {launch_owners[pane_id] for pane in panes
                     if (pane_id := _text(pane, "pane_id")) in launch_owners and _text(pane, "tab_id") in parent_tabs}
    states: list[WorkerPane] = []
    for row in selected:
        matches = scan.found.get(row.id, [])
        if len(matches) > 1:
            states.append(_uncertain(row, "duplicate native identities; panes retained"))
            continue
        if matches:
            pane = matches[0]
            identity, terminal = _text(pane, "pane_id"), _text(pane, "terminal_id")
            conflicts = [key for key, found in scan.found.items() if key != row.id and pane in found]
            if not terminal or sum(_text(item, "terminal_id") == terminal for item in panes) != 1 or conflicts:
                states.append(_uncertain(row, "terminal identity is missing, duplicated, or shared"))
            else:
                states.append(OpenWorker(row, identity, terminal, statuses.get(identity, herdr.AgentStatus.UNKNOWN)))
            continue
        if isinstance(read.launches, LaunchRecordsUnavailable):
            states.append(_uncertain(row, read.launches.reason))
            continue
        recovery = [] if row.id not in launched_here else [pane for pane in pane_launch.reference_panes(
                    pane_launch.StaffLaunchReference(row.id), record, client, read.launches.entries,
                    evidence=pane_launch.NativePaneEvidence(panes, scan))
                    if launch_owners.get(_text(pane, "pane_id")) == row.id
                    and _text(pane, "tab_id") in parent_tabs
                    and not any(pane in scan.found.get(sibling.id, []) for sibling in workers)]
        related_unknown = [item for item in scan.unknown
                           if launch_owners.get(item.pane) == row.id and item.tab in parent_tabs]
        if related_unknown:
            unknown = related_unknown[0]
            location = next(pane for pane in panes if _text(pane, "pane_id") == unknown.pane)
            states.append(ProcessUnknownWorker(row, unknown.pane, _text(location, "terminal_id"),
                                               _worker_reuse_reason(unknown)))
        elif len(recovery) > 1:
            states.append(_uncertain(row, "multiple recovery panes"))
        elif recovery:
            pane = recovery[0]
            identity, terminal = _text(pane, "pane_id"), _text(pane, "terminal_id")
            if not terminal or sum(_text(item, "terminal_id") == terminal for item in panes) != 1:
                states.append(_uncertain(row, "recovery terminal identity is missing or duplicated"))
                continue
            owners = [key for key, found in scan.found.items() if pane in found]
            if owners:
                states.append(_uncertain(row, "recovery pane belongs to another native session"))
                continue
            states.append(StoppedWorker(row, identity, terminal))
        elif not isinstance(selection, SelectedWorkers) and blocking:
            if incomplete:
                states.append(_uncertain(row, "pane evidence is incomplete; absence is unproved"))
            elif any(item.changing for item in blocking):
                states.append(UncertainWorker(row, "a pane is changing; absence is unproved"))
            else:
                pending_codex = next((item for item in blocking if item.codex_identity_pending), None)
                cause = "a pane is starting" if pending_codex is None else _worker_reuse_reason(pending_codex)
                states.append(UncertainWorker(row, f"{cause}; absence is unproved"))
        else:
            states.append(ClosedWorker(row))
    terminals: frozenset[str] = frozenset()
    if isinstance(selection, (SelectedWorkers, SelectedWorkerRows)):
        worker_ids = {row.id for row in workers}
        terminals = frozenset(_text(pane, "terminal_id") for pane in panes
            if (launch_owners.get(_text(pane, "pane_id")) in worker_ids
                or any(pane in scan.found.get(row.id, []) for row in workers))
            and _text(pane, "tab_id") in parent_tabs)
    return PaneEvidence(panes, scan, states, terminals, frozenset(parent_tabs))


def _evidence(parent: StaffId, record: staff.StaffSnapshot, client: herdr.Herdr, *,
              selection: SelectedWorkers | SelectedWorkerRows | AllWorkers = AllWorkers.CURRENT) -> PaneEvidence:
    return _parent_evidence(parent, record, _read_panes(record, client), client, selection=selection)


class WorkerNotObserved(Enum):
    CURRENT = "the worker has no observation"


def observe_selected(parent: StaffId, record: staff.StaffSnapshot, names: Sequence[WorkerName]) -> list[WorkerPane]:
    """Judge the requested rows from one complete identity scan."""
    selection = SelectedWorkers(frozenset(name.value for name in names))
    return _evidence(parent, record, _client(), selection=selection).states


def observe_worker(parent: StaffId, row: staff.StaffRow, record: staff.StaffSnapshot) -> WorkerPane | WorkerNotObserved:
    """Read all pane identities and judge the selected worker."""
    current = record.by_id(row.id)
    if current is None:
        return WorkerNotObserved.CURRENT
    states = observe_selected(parent, record, [WorkerName.parse(current.name)])
    return next((state for state in states if state.row.id == current.id), WorkerNotObserved.CURRENT)


def observe(parent: StaffId, record: staff.StaffSnapshot) -> list[WorkerPane]:
    return _evidence(parent, record, _client()).states


def run_execution_blocker(run: Path, record: staff.StaffSnapshot, owner: StaffId,
                          identities: frozenset[StaffId]) -> unit_runs.RunExecutionState:
    """Check execution and launch locks without using reply evidence."""
    for path in _worker_lock_path("").parent.glob(f"{owner}-*.lock"):
        try:
            with path.open("r") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return unit_runs.RunExecutionBlocker(f"{path.stem}: a worker operation is in progress")
        except FileNotFoundError:
            continue
    for identity in sorted(identities):
        row = record.by_id(identity)
        if row is None or base_kind(row.kind) != "worker":
            continue
        parent = record.parent_of(row)
        if parent is None:
            return unit_runs.RunExecutionBlocker(f"{row.name}: the worker owner is unavailable")
        if worker_run(row, record=record).resolve() != run.resolve():
            continue
        state = observe_worker(parent.id, row, record)
        if isinstance(state, (ClosedWorker, StoppedWorker)):
            continue
        if not isinstance(state, OpenWorker) or not state.status.idle:
            return unit_runs.RunExecutionBlocker(f"{row.name}: the worker can still be running")
        if isinstance(locked := check_worker_lock(row), Kept):
            return unit_runs.RunExecutionBlocker(f"{row.name}: {locked.blocker}")
    return unit_runs.NoRunExecutionBlocker.IDLE


def observe_parents(parents: Sequence[staff.StaffRow], record: staff.StaffSnapshot, *,
                    selection: SelectedWorkerRows | AllWorkers = AllWorkers.CURRENT) -> dict[StaffId, list[WorkerPane]]:
    """Judge the selected workers of these parents from one pane read."""
    if not parents:
        return {}
    client = _client()
    read = _read_panes(record, client)
    return {parent.id: _parent_evidence(parent.id, record, read, client, selection=selection).states for parent in parents}


def worker_state(observed: WorkerPane) -> Literal["idle", "busy", "unknown"]:
    """Use one activity rule for staff workers and held roles."""
    if isinstance(observed, OpenWorker):
        return "idle" if observed.status in (herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE) else "unknown" if observed.status == herdr.AgentStatus.UNKNOWN else "busy"
    if isinstance(observed, (StoppedWorker, ClosedWorker)):
        return "idle"
    return "unknown"


def selected_pane(panes: Sequence[Mapping[str, object]], candidates: Sequence[Mapping[str, object]],
                  name: str) -> Mapping[str, object] | herdr.NoPane:
    """Require one candidate with a unique terminal."""
    if not candidates:
        return herdr.NoPane(name)
    if len(candidates) != 1:
        raise ValueError(f"{name}: several panes match")
    pane = candidates[0]
    terminal = pane.get("terminal_id")
    if not terminal or sum(item.get("terminal_id") == terminal for item in panes) != 1:
        raise ValueError(f"{name}: terminal identity is missing or duplicated")
    return pane


def worker_fallback_run(parent: staff.StaffRow, *,
                        record: staff.StaffSnapshot | unit_runs.RunStaffAtUse = unit_runs.RunStaffAtUse.LOCAL) -> Path:
    """Use an inherited run only when its staff owner matches the current parent."""
    record = staff.local_snapshot() if isinstance(record, unit_runs.RunStaffAtUse) else record
    current = record.by_id(parent.id)
    if current is not None and (supplied := unit_runs.environ("RUN_DIR")):
        fields = worker_lifecycle.read_json_object(Path(supplied) / recorder_state.STATE_FILENAME)
        if fields.get(unit_runs.OWNER_FIELD) == current.id:
            return Path(supplied)
    return unit_runs.staff_run_folder(parent.id)


def parent_run_roots() -> tuple[Path, ...]:
    design_root = cast(Callable[[], Path], import_module("scripts.astra.design_roles").state_root)()
    return unit_runs.ASTRA_RUN_ROOT, design_root


def parent_run_index(record: staff.StaffSnapshot, *,
                     read: Callable[[Path], dict[str, object]] | None = None,
                     includes: Callable[[Path], bool] | None = None) -> dict[str, list[str]]:
    """Read the launcher's run roots once for all parent sessions."""
    root_override = os.environ.get("ROSTER_RUN_ROOT")
    roots = parent_run_roots()
    if read is None and includes is None:
        return unit_runs.held_by_session(root_override, record=record, additional_roots=roots)
    read = run_state if read is None else read
    seen: set[str] = set()
    folders: list[Path] = []
    for root in (root_override, *roots):
        for directory in unit_runs.run_roots(root):
            try:
                with os.scandir(directory) as entries:
                    names = sorted((entry.name, entry.is_symlink()) for entry in entries if entry.is_dir())
            except OSError:
                continue
            real = os.path.realpath(directory)
            for name, linked in names:
                folder = os.path.join(real, name)
                if linked:
                    folder = os.path.realpath(folder)
                if folder not in seen:
                    seen.add(folder)
                    folders.append(directory / name)
    found: dict[str, list[str]] = {}
    for folder in folders:
        if (includes is not None and not includes(folder)) or not (folder / unit_runs.STATE_FILE).is_file():
            continue
        try:
            fields = read(folder)
            owner = unit_runs.recorded_run_owner(fields, record)
        except (OSError, ValueError):
            session = unit_runs.director(folder, record=record)
        else:
            if isinstance(owner, staff.StaffRow):
                session = owner.current_session
            elif isinstance(owner, unit_runs.RunOwnerRetired):
                session = ""
            else:
                session = unit_runs.director(folder, record=record)
        found.setdefault(session, []).append(str(folder))
    return found


def run_state(run: Path) -> dict[str, object]:
    return worker_lifecycle.read_json_object(run / recorder_state.STATE_FILENAME)


@dataclass(frozen=True)
class ParentRuns:
    pass_candidates: tuple[Path, ...]
    default_run: Path


def worker_run_directories(record: staff.StaffSnapshot, *, scanned: dict[str, list[str]] | None = None,
                           read: Callable[[Path], dict[str, object]] | None = None) -> unit_runs.LauncherRunDirectories:
    """Resolve each worker through the launcher and retain its candidate directories."""
    return _worker_run_directories(record, scanned=scanned, read=read)


def worker_detached_directories(record: staff.StaffSnapshot) -> unit_runs.LauncherRunDirectories:
    """Find where detached work can run without selecting a worker's primary pass."""
    def has_detached_directory(run: Path) -> bool:
        try:
            _ = (run / worker_lifecycle.DETACHED_RUNS_DIR).lstat()
        except FileNotFoundError:
            return False
        except OSError:
            # Let the detached reader report errors in this directory.
            pass
        return True

    return _worker_run_directories(record, detached_only=has_detached_directory)


def _worker_run_directories(record: staff.StaffSnapshot, *, scanned: dict[str, list[str]] | None = None,
                            read: Callable[[Path], dict[str, object]] | None = None,
                            detached_only: Callable[[Path], bool] | None = None) -> unit_runs.LauncherRunDirectories:
    workers = [*record.find(kind="worker"), *record.find(kind="test_worker")]
    if not workers:
        return unit_runs.LauncherRunDirectories({}, {})

    if read is None:
        read = cache(run_state)
        if scanned is None:
            scanned = parent_run_index(record, read=read, includes=detached_only)
    elif scanned is None:
        scanned = parent_run_index(record)
    linked = progress_history.recorded_dispatch_runs(row.id for row in workers)
    held_for_session = unit_runs.held_lookup(scanned, record=record)

    @cache
    def newest_by_worker(run: Path) -> dict[StaffId, dict[str, object]]:
        return _index_worker_passes(_run_state(run, read), record)

    @cache
    def selected_runs(runs: ParentRuns, linked_run: Path | None) -> dict[StaffId, Path]:
        candidates = dict.fromkeys((*runs.pass_candidates,
                                    *(() if linked_run is None else (linked_run,)), runs.default_run))
        latest: dict[StaffId, tuple[float, Path]] = {}
        for run in candidates:
            for worker, passed in newest_by_worker(run).items():
                started = _pass_started_at(passed)
                if worker not in latest or started > latest[worker][0]:
                    latest[worker] = (started, run)
        return {worker: run for worker, (_, run) in latest.items()}

    parents: dict[StaffId, tuple[ParentRuns, tuple[Path, ...]]] = {}
    found: dict[StaffId, tuple[Path, ...]] = {}
    for row in workers:
        parent = record.parent_of(row) or row
        if parent.id not in parents:
            held = held_for_session(str(parent.current_session))
            fallback = worker_fallback_run(parent, record=record)
            runs = _parent_runs(parent, held, read=read)
            parents[parent.id] = (runs, (*runs.pass_candidates, fallback))
        runs, shared = parents[parent.id]
        dispatched = linked[row.id].directory if row.id in linked else None
        candidates = (*shared, *((dispatched,) if dispatched is not None else ()))
        if detached_only is not None:
            found[row.id] = tuple(dict.fromkeys(candidates))
            continue
        try:
            selected = (selected_runs(runs, dispatched).get(row.id, runs.default_run)
                        if parent is not row
                        else worker_run(row, record=record, scanned=scanned))
        except recorder_state.OldRecorderState as error:
            print(error, file=sys.stderr)
            # Detached records prove their worker by staff id.
            selected = runs.default_run
        found[row.id] = tuple(dict.fromkeys((selected, *candidates)))
    return unit_runs.LauncherRunDirectories(found, scanned)


def assignment_status_evidence(record: staff.StaffSnapshot, worker_id: StaffId, runs: Iterable[Path], *,
                               scanned: dict[str, list[str]] | None = None,
                               ) -> tuple[session_state.RunningDetachedWork, progress_history.VerifyAssignmentStatusOwnership]:
    """Find the recorders and detached runs that can own an assignment status file."""
    directories = worker_run_directories(record, scanned=scanned)
    known_runs = {run.resolve() for run in runs}
    known_runs.update(Path(run).resolve() for folders in directories.by_session.values() for run in folders)
    known_runs.update(run.resolve() for folders in directories.by_worker.values() for run in folders)
    known_runs.update(row.run.path.resolve() for row in record.rows if isinstance(row.run, staff.OpenRun))
    status_runs = tuple(sorted(known_runs))
    detached_directories = unit_runs.LauncherRunDirectories(
        {**directories.by_worker, worker_id: status_runs}, directories.by_session)
    detached = session_state.running_detached_work(record, worker_runs=detached_directories)
    return detached, progress_history.VerifyAssignmentStatusOwnership(
        status_runs, detached.staff_ids | detached.unreadable_workers)


def release_interrupted_assignment_statuses(row: staff.StaffRow, runs: Sequence[Path], *,
                                            lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE,
                                            read: Callable[[Path], dict[str, object]] = run_state) -> None:
    """Release stale status files under the worker lock."""
    stale_runs = [run for run in runs if any(progress_history.running_ended_assignment_statuses(
        read(run), row.id, interrupted_only=True))]
    if not stale_runs or not isinstance(row.parent, staff.ReportsTo):
        return
    with ExitStack() as operations:
        hold = (operations.enter_context(worker_lock(row.parent.id, WorkerName.parse(row.name)))
                if isinstance(lock, WorkerLockAtUse) else lock)
        if isinstance(hold, Kept):
            return
        record = staff.initial_snapshot()
        current = record.by_id(row.id)
        if current is None or not hold.owns(current) or current.current_session != row.current_session:
            return
        _, ownership = assignment_status_evidence(record, row.id, runs)
        for run in stale_runs:
            _ = progress_history.release_ended_assignment_statuses(run, row.id, ownership, interrupted_only=True)


@final
class PassRuns:
    """Find the pass runs of many workers with one read of each run state."""

    def __init__(self, record: staff.StaffSnapshot, *, scanned: dict[str, list[str]] | None = None) -> None:
        self._record = record
        self._read = cache(run_state)
        self._directories = worker_run_directories(record, scanned=scanned, read=self._read)

    def of(self, row: staff.StaffRow) -> tuple[Path, ...]:
        """Return the worker's primary run and every other run that has a pass for the worker."""
        found = self._directories.by_worker.get(row.id)
        if not found:
            raise ValueError(f"worker {row.name}: run is unknown")
        return self.with_primary(row, found[0])

    def dispatches(self, row: staff.StaffRow) -> tuple[
            progress_history.ActiveDispatch | progress_history.NoActiveDispatch | progress_history.ActiveDispatchUnavailable, ...]:
        """Return the active pass state of the worker in each of its pass runs."""
        return tuple(progress_history.active_dispatch(row.id, run, record=self._record, read=self._read) for run in self.of(row))

    def with_primary(self, row: staff.StaffRow, primary: Path) -> tuple[Path, ...]:
        """Return this primary run and every other run that has a pass for the worker."""
        return (primary, *(run for run in self._directories.by_worker.get(row.id, ())
                           if run != primary and _worker_passes_in(row, self._read(run), self._record)))


def worker_pass_runs(row: staff.StaffRow, primary: Path, record: staff.StaffSnapshot, *,
                     scanned: dict[str, list[str]] | None = None) -> tuple[Path, ...]:
    """Include the primary run and every other run that has a pass for the worker."""
    selected = replace(record, rows=tuple(member for member in record.rows if base_kind(member.kind) != "worker" or member.id == row.id))
    return PassRuns(selected, scanned=scanned).with_primary(row, primary)


def worker_run(member: staff.StaffRow, *,
               record: staff.StaffSnapshot | unit_runs.RunStaffAtUse = unit_runs.RunStaffAtUse.LOCAL,
               scanned: dict[str, list[str]] | None = None) -> Path:
    """Find dispatches by fixed worker id within the current parent's runs."""
    record = staff.local_snapshot() if isinstance(record, unit_runs.RunStaffAtUse) else record
    current = record.by_id(member.id)
    if current is None:
        return unit_runs.staff_run_folder(member.id)
    member = current
    parent = record.parent_of(member) if base_kind(member.kind) == "worker" else member
    if parent is None:
        return unit_runs.staff_run_folder(member.id)
    if scanned is None:
        scanned = parent_run_index(record)
    read = cache(run_state)
    held = unit_runs.held(str(parent.current_session), record=record, scanned=scanned)
    runs = _parent_runs(parent, held, read=read)
    if base_kind(member.kind) != "worker":
        return runs.default_run

    dispatched = progress_history.recorded_dispatch_run(member.id)
    linked = dispatched.directory if isinstance(dispatched, progress_history.RecordedDispatchRun) else None
    return _worker_run_in(runs, linked, lambda run: _pass_in(member, _run_state(run, read), record))


def _parent_runs(parent: staff.StaffRow, held: list[str], *, read: Callable[[Path], dict[str, object]]) -> ParentRuns:
    """Choose a run for startup and keep the pass lookup order."""
    recorded = (parent.run.path,) if isinstance(parent.run, staff.OpenRun) else ()
    runs = dict.fromkeys((*recorded, *(Path(run) for run in held)))
    if supplied := unit_runs.environ("RUN_DIR"):
        directory = Path(supplied)
        fields = read(directory)
        if fields.get(unit_runs.OWNER_FIELD) == parent.id:
            _ = runs.setdefault(directory)
            if not unit_runs.terminal_run(fields):
                return ParentRuns(tuple(runs), directory)
    first = next((run for run in runs if not unit_runs.terminal_run(read(run))),
                 unit_runs.staff_run_folder(parent.id))
    return ParentRuns(tuple(runs), first)


def _worker_run_in(runs: ParentRuns, linked: Path | None,
                   newest_pass: Callable[[Path], dict[str, object]]) -> Path:
    """Select the parent run or linked run that holds the worker's newest pass."""
    candidates = dict.fromkeys((*runs.pass_candidates, *(() if linked is None else (linked,)), runs.default_run))
    passes = [(run, passed) for run in candidates if (passed := newest_pass(run))]
    return max(passes, key=lambda item: _pass_started_at(item[1]))[0] if passes else runs.default_run


def _run_state(run: Path, read: Callable[[Path], dict[str, object]] = run_state) -> dict[str, object]:
    state = read(run)
    recorder_state.require_current_shape(run / recorder_state.STATE_FILENAME, state)
    return state


def _passes(state: dict[str, object]) -> list[dict[str, object]]:
    value = state.get("pass", {})
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    return [fields] if "instance_id" in fields else [cast(dict[str, object], item)
        for item in fields.values() if isinstance(item, dict)]


def _pass_started_at(item: dict[str, object]) -> float:
    value = item.get("started_at")
    return value if isinstance(value, (int, float)) else float("-inf")


def _index_worker_passes(fields: dict[str, object], record: staff.StaffSnapshot) -> dict[StaffId, dict[str, object]]:
    """Index the newest pass for each worker of the recorded owner."""
    owner = unit_runs.run_owner(fields, record)
    newest: dict[StaffId, dict[str, object]] = {}
    if not isinstance(owner, staff.StaffRow):
        return newest
    parent = staff.ReportsTo(owner.id)
    for item in reversed(_passes(fields)):
        worker_id = item.get("worker_id")
        if not isinstance(worker_id, str):
            continue
        worker = record.by_id(staff.StaffId(worker_id))
        if worker is None or base_kind(worker.kind) != "worker" or worker.parent != parent:
            continue
        previous = newest.get(worker.id)
        if previous is None or _pass_started_at(item) > _pass_started_at(previous):
            newest[worker.id] = item
    return newest


def worker_pass(row: staff.StaffRow, run: Path, *,
                record: staff.StaffSnapshot | None = None) -> dict[str, object]:
    """Select the fixed participant after checking its current staff parent."""
    record = staff.local_snapshot() if record is None else record
    return _pass_in(row, _run_state(run), record)


def _pass_in(row: staff.StaffRow, fields: dict[str, object], record: staff.StaffSnapshot) -> dict[str, object]:
    no_pass: dict[str, object] = {}
    return max(_worker_passes_in(row, fields, record), key=_pass_started_at, default=no_pass)


def _worker_passes_in(row: staff.StaffRow, fields: dict[str, object],
                      record: staff.StaffSnapshot) -> list[dict[str, object]]:
    current = record.by_id(row.id)
    owner = unit_runs.run_owner(fields, record)
    if (current is None or base_kind(current.kind) != "worker" or not isinstance(owner, staff.StaffRow)
            or current.parent != staff.ReportsTo(owner.id)):
        return []
    return [item for item in reversed(_passes(fields)) if item.get("worker_id") == current.id]


def dispatch_role(row: staff.StaffRow) -> WorkerRole | WorkerRoleUnavailable:
    """Read the worker role from its staff row."""
    return row.role.value if isinstance(row.role, staff.KnownWorkerRole) else WorkerRoleUnavailable("dispatch role is unavailable")


class NoTranscriptTurn(Enum):
    UNRECORDED = "no verified turn after the dispatch prompt"


@dataclass(frozen=True)
class TranscriptCursor:
    """Identify a boundary within one transcript stream."""

    stream: str
    position: int
    prefix: str

    def at_or_after(self, boundary: TranscriptCursor) -> bool:
        return self.stream == boundary.stream and self.position >= boundary.position

    @classmethod
    def from_json(cls, value: object) -> TranscriptCursor | NoTranscriptTurn:
        if not isinstance(value, dict):
            return NoTranscriptTurn.UNRECORDED
        fields = cast(dict[str, object], value)
        stream, position, prefix = fields.get("stream"), fields.get("position"), fields.get("prefix")
        if (not isinstance(stream, str) or not stream or not isinstance(position, int) or isinstance(position, bool)
                or position < 1 or not isinstance(prefix, str) or not re.fullmatch(r"[a-f0-9]{64}", prefix)):
            return NoTranscriptTurn.UNRECORDED
        return cls(stream, position, prefix)


def worker_input_digest(text: str) -> str:
    """Hash the input text with the transcript's trailing whitespace rule."""
    return hashlib.sha256(text.rstrip().encode()).hexdigest()


def transcript_stream(row: staff.StaffRow, source: Path) -> str:
    return f"{row.current_session}:{uncompressed_path(source.resolve())}"


def transcript_record_cursors[T: str | dict[str, object] | worker_admission.TornTranscriptRecord](
    entries: Iterable[T], stream: str,
) -> Generator[tuple[T, TranscriptCursor]]:
    """Identify each record by its position and the hash of the transcript prefix."""
    prefix = hashlib.sha256()
    for position, entry in enumerate(entries, 1):
        data = None if isinstance(entry, worker_admission.TornTranscriptRecord) else entry
        prefix.update(json.dumps(data, sort_keys=True).encode() + b"\n")
        yield entry, TranscriptCursor(stream, position, prefix.hexdigest())


def transcript_turn_boundary(fields: dict[str, object]) -> bool:
    if fields.get("type") == "system" and fields.get("subtype") == "turn_duration":
        return True
    if fields.get("type") == "event_msg":
        payload = fields.get("payload")
        return (isinstance(payload, dict)
                and cast(dict[str, object], payload).get("type") in ("task_complete", "turn_aborted"))
    return False


def transcript_tail_torn(path: Path) -> bool:
    """The last transcript line has no newline yet, so a write is in progress; False for an archive or a read error."""
    from scripts.lib import transcripts

    try:
        source = transcripts.transcript_source(path)
        if source.suffix == ".zst":
            return False
        with source.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            if not size:
                return False
            _ = stream.seek(size - 1)
            return stream.read(1) != b"\n"
    except (OSError, ValueError):
        return False


def transcript_turn_error(fields: dict[str, object]) -> str:
    """Give the error text of a Codex turn end record; "" when the record has no error."""
    payload = fields.get("payload")
    failure = cast(dict[str, object], payload).get("error") if isinstance(payload, dict) else None
    if not isinstance(failure, dict):
        return ""
    return str(cast(dict[str, object], failure).get("message", "")).strip() or "no error text"


@dataclass(frozen=True)
class TranscriptTurnEvent:
    """A Codex turn start (error None) or turn end (error "" when the turn ended without one)."""

    at: float
    error: str | None


def transcript_turn_events(source: Path, identity: str, since: float) -> tuple[TranscriptTurnEvent, ...] | None:
    """Read the turn starts and ends after a time in one pass; give None when the transcript is unreadable."""
    if not source.is_absolute() or not identity:
        return None
    events: list[TranscriptTurnEvent] = []
    try:
        if file_lock.device_key(source) != identity:
            return None
        records = worker_admission.transcript_records(
            source, boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL)
        for fields in records:
            if isinstance(fields, worker_admission.TornTranscriptRecord):
                return None
            at = rollouts.parse_timestamp(fields.get("timestamp"))
            payload = fields.get("payload")
            if at is None or at.timestamp() <= since or fields.get("type") != "event_msg" or not isinstance(payload, dict):
                continue
            message = cast(dict[str, object], payload)
            if message.get("type") == "task_started":
                events.append(TranscriptTurnEvent(at.timestamp(), None))
            elif transcript_turn_boundary(fields):
                events.append(TranscriptTurnEvent(at.timestamp(), transcript_turn_error(fields)))
        return tuple(events) if file_lock.device_key(source) == identity else None
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return None


def turn_error_after(events: tuple[TranscriptTurnEvent, ...], since: float) -> str:
    """Give the error that ended the last turn after a time; "" when that turn ended without one or still runs."""
    error = ""
    for event in events:
        if event.at > since:
            error = event.error or ""
    return error


def transcript_shows_turn_end_without_result(source: Path, identity: str, run_id: str, attempted_at: float) -> bool:
    """Check the transcript that the send recorded for a later turn end and no receipt."""
    if not source.is_absolute() or not identity:
        return False
    marker = f"Detached run: {run_id}"
    ended = False
    try:
        if file_lock.device_key(source) != identity:
            return False
        records = worker_admission.transcript_records(
            source, boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL)
        for fields in records:
            if isinstance(fields, worker_admission.TornTranscriptRecord):
                return False
            if fields.get("isMeta") is True:
                continue
            entry = worker_admission.transcript_entry(fields, set())
            if entry.startswith("user:\n") and marker in entry.splitlines()[1:]:
                return False
            if transcript_turn_boundary(fields):
                at = rollouts.parse_timestamp(fields.get("timestamp"))
                ended |= at is not None and at.timestamp() > attempted_at
        return ended and file_lock.device_key(source) == identity
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return False


def transcript_quiet_since(source: Path, identity: str, attempted_at: float) -> bool:
    """Check that the transcript the send recorded has no entry after the attempt."""
    if not source.is_absolute() or not identity:
        return False
    try:
        if file_lock.device_key(source) != identity:
            return False
        records = worker_admission.transcript_records(
            source, boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL)
        for fields in records:
            if isinstance(fields, worker_admission.TornTranscriptRecord):
                return False
            # Entries without a time are session metadata, never input.
            at = rollouts.parse_timestamp(fields.get("timestamp"))
            if at is not None and at.timestamp() > attempted_at:
                return False
        return file_lock.device_key(source) == identity
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return False


def _transcript_messages(row: staff.StaffRow) -> list[str] | Kept:
    try:
        backend = staff.backend(row)
        if isinstance(backend, staff.BackendUnavailable):
            return Kept("worker transcript backend is unavailable")
        source = worker_admission.transcript_source(row, backend)
        entries = list(worker_admission.transcript_entries(source, set()))
        if any(isinstance(entry, worker_admission.TornTranscriptRecord) for entry in entries):
            return Kept("worker transcript has incomplete records")
        return [entry for entry in entries if isinstance(entry, str) and entry]
    except (OSError, ValueError) as error:
        return Kept(f"completion evidence is unavailable: {error}")


def _completed_turn(row: staff.StaffRow, dispatch: object) -> CloseAllowed | Kept:
    messages = _transcript_messages(row)
    if isinstance(messages, Kept):
        return messages
    if (not isinstance(dispatch, str) or not dispatch or not messages
            or not messages[-1].startswith("assistant:\n")
            or not any(worker_admission.reply_ends_dispatch(messages[-1], identity)
                       for identity in (dispatch, stage_two_completion_id(dispatch)))):
        return Kept("last turn does not end with the dispatch DONE line")
    return CloseAllowed()


@dataclass(frozen=True)
class PassDetachedResults:
    instance_id: str
    started_at: float
    live_runs_checked: bool


class RecordedCompletionEvidence(Protocol):
    def completion_close_evidence(self, row: staff.StaffRow, delivery: pass_recorder.DispatchDelivery, *,
                                  run: Path, reply_file: str) -> CloseAllowed | Kept: ...

    def pass_reply_evidence(self, row: staff.StaffRow, delivery: pass_recorder.DispatchDelivery, *,
                            run: Path, reply_file: str, require_completion: bool,
                            detached_results: PassDetachedResults) -> CloseAllowed | Kept: ...


def recorded_completion_close(row: staff.StaffRow, run: Path, passed: dict[str, object], *,
                              worker_is_working: bool = False) -> CloseAllowed | Kept:
    """Accept a finished hook or check the saved reply against the transcript."""

    completion = progress_history.hook_completion(passed)
    if isinstance(completion, progress_history.HookCompletion) and completion.finished:
        return Kept("agent state is working") if worker_is_working else CloseAllowed()
    delivery = pass_recorder.dispatch_delivery(passed)
    if not delivery.line or not delivery.completion_id:
        return Kept("the dispatch has no saved completion id")
    reply_file = completion.reply_file if isinstance(completion, progress_history.HookCompletion) else delivery.reply_file
    receipts = cast(RecordedCompletionEvidence, cast(object, import_module("scripts.production.worker")))
    return receipts.completion_close_evidence(row, delivery, run=run, reply_file=reply_file)


NO_FINAL_REPLY = "last turn does not end with an assistant reply"


def _final_reply(row: staff.StaffRow) -> CloseAllowed | Kept:
    messages = _transcript_messages(row)
    if isinstance(messages, Kept):
        return messages
    if not messages or not messages[-1].startswith("assistant:\n"):
        return Kept(NO_FINAL_REPLY)
    return CloseAllowed()


@dataclass(frozen=True)
class DispatchHoldsWorker:
    reason: str | CompletionRecovery
    parked: bool = False

    @property
    def blocker(self) -> str:
        return self.reason if isinstance(self.reason, str) else self.reason.value


@dataclass(frozen=True)
class CompletedWorkerPass:
    dispatch_id: str


class StoppedPassCleanup(Enum):
    COMPLETE = "no stop cleanup needs a retry"
    RETRY = "retry the stop cleanup"


class StoppedDiagnosticRecovery(Enum):
    SETTLED = "all diagnostics were delivered"
    PENDING = "diagnostic delivery remains pending"
    UNREADABLE = "diagnostic evidence is unreadable"


@dataclass(frozen=True)
class StoppedRunPassCompletion:
    outcome: str
    send_notice: Callable[[], StoppedPassCleanup]


class NoOwningPanePass(Enum):
    UNRECORDED = "the run has no open or stopped pane pass"


class ReleasedWorkerPass(Enum):
    NO_PROMPT_DELIVERED = "no prompt was delivered"
    ENDED = "the pass ended"
    STALE_ACTIVE = "the launcher ended without finishing the pass"


WorkerDispatchState = DispatchHoldsWorker | CompletedWorkerPass | ReleasedWorkerPass


class DispatchLockAvailable(Enum):
    AVAILABLE = "the dispatch lock does not block this operation"


def check_worker_lock(row: staff.StaffRow,
                      lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE, *,
                      include_name: bool = False) -> DispatchLockAvailable | Kept:
    """Check the fixed-ID lock and optionally the name lock without creating files."""
    if not isinstance(lock, WorkerLockHold) or not lock.owns(row):
        paths = [_worker_lock_path(row.id)]
        if include_name and isinstance(row.parent, staff.ReportsTo):
            paths.insert(0, _worker_name_lock_path(row.parent.id, row.name))
        for path in paths:
            try:
                with path.open("r") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return Kept("dispatch lock is held")
            except FileNotFoundError:
                continue
    return DispatchLockAvailable.AVAILABLE


class RunningDetachedWorkers(Protocol):
    @property
    def staff_ids(self) -> frozenset[staff.StaffId]: ...

    @property
    def unreadable_workers(self) -> frozenset[staff.StaffId]: ...


class DetachedWorkAtUse(Enum):
    READ = "read detached runs for this worker"


def worker_dispatch_state(row: staff.StaffRow, run: Path,
                          lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE, *,
                          detached: RunningDetachedWorkers | DetachedWorkAtUse = DetachedWorkAtUse.READ,
                          record: staff.StaffSnapshot | None = None, related_runs: Sequence[Path] = (),
                          read: Callable[[Path], dict[str, object]] = run_state,
                          ) -> WorkerDispatchState:
    """Check the worker lock, detached runs, and all saved passes for this worker."""

    locked = check_worker_lock(row, lock)
    if isinstance(locked, Kept):
        return DispatchHoldsWorker(locked.blocker)
    if isinstance(detached, DetachedWorkAtUse):
        live_runs = cast(Callable[..., Sequence[object]], import_module("scripts.agents.detached_runs").live_runs)
        live = bool(live_runs(run / "detached_runs", row.name, identity=row.id))
    else:
        if row.id in detached.unreadable_workers:
            return DispatchHoldsWorker("a detached run record is unreadable")
        live = row.id in detached.staff_ids
    if live:
        membership = staff.local_snapshot() if record is None else record
        passed = _pass_in(row, _run_state(run, read), membership)
        return DispatchHoldsWorker("a detached run is live", parked=progress_history.parked_worker_pass(passed))
    record = staff.local_snapshot() if record is None else record
    if isinstance(detached, DetachedWorkAtUse):
        # Direct pane operations use the current pass.
        passed = worker_pass(row, run, record=record)
        if passed:
            return _pass_dispatch_state(row, run, passed, passed.get("status"), passed.get("instance_id"),
                                        live_runs_checked=False)
        passes = []
    else:
        passes = [(directory, item) for directory in dict.fromkeys((run, *related_runs))
                  for item in _worker_passes_in(row, _run_state(directory, read), record)]
    if not passes:
        latest = progress_history.last_dispatch(row.id)
        if isinstance(latest, progress_history.DispatchHistoryUnknown):
            return DispatchHoldsWorker(latest.reason)
        if (not isinstance(latest, progress_history.RecordedDispatch)
                or latest.status is progress_history.DispatchDetailNotRecorded.UNRECORDED):
            return ReleasedWorkerPass.NO_PROMPT_DELIVERED
        return _pass_dispatch_state(row, run, {}, latest.status, latest.instance_id, live_runs_checked=False)

    passes.sort(key=lambda item: _pass_started_at(item[1]), reverse=True)
    directory, passed = passes[0]
    newest = _pass_dispatch_state(row, directory, passed, passed.get("status"), passed.get("instance_id"),
                                  live_runs_checked=True)
    if isinstance(newest, DispatchHoldsWorker):
        return newest
    for directory, passed in passes[1:]:
        if passed.get("status") == "active":
            state = _pass_dispatch_state(row, directory, passed, "active", passed.get("instance_id"),
                                         live_runs_checked=True)
            if isinstance(state, DispatchHoldsWorker):
                return state
    return newest


def _pass_dispatch_state(row: staff.StaffRow, run: Path, passed: dict[str, object], status: object,
                         dispatch: object, *, live_runs_checked: bool) -> WorkerDispatchState:
    if status == "canceled":
        return ReleasedWorkerPass.ENDED
    delivery = pass_recorder.dispatch_delivery(passed)
    completion = progress_history.hook_completion(passed)
    active = status == "active" and bool(delivery.line)
    finished = isinstance(completion, progress_history.HookCompletion) and completion.finished
    reply_ended = (isinstance(completion, progress_history.HookCompletion) and completion.outcome == "stopped"
                   and completion.stopped_reply is progress_history.StoppedReplyDisposition.ENDED_WITHOUT_DONE)
    if active or (delivery.line and delivery.completion_id and not (finished or reply_ended)):
        evidence = cast(RecordedCompletionEvidence, cast(object, import_module("scripts.production.worker")))
        reply_file = completion.reply_file if isinstance(completion, progress_history.HookCompletion) else delivery.reply_file
        started_at = _pass_started_at(passed)
        hold = evidence.pass_reply_evidence(row, delivery, run=run, reply_file=reply_file, require_completion=active,
            detached_results=PassDetachedResults(dispatch if isinstance(dispatch, str) else "",
                                               0 if started_at == float("-inf") else started_at, live_runs_checked))
        if isinstance(hold, Kept):
            return DispatchHoldsWorker(hold.reason, parked=progress_history.parked_worker_pass(passed))
        if active:
            return CompletedWorkerPass(dispatch if isinstance(dispatch, str) else "")
    if status == "completed":
        if isinstance(completion, progress_history.HookCompletion) and completion.outcome == "done":
            return ReleasedWorkerPass.ENDED
        return CompletedWorkerPass(dispatch if isinstance(dispatch, str) else "")
    if status == "active":
        pid, command = passed.get("launcher_pid"), passed.get("launcher_command")
        if isinstance(pid, int) and isinstance(command, list):
            parts = cast(list[object], command)
            if len(parts) > 1 and all(isinstance(part, str) for part in parts):
                saved = cast(list[str], parts)
                launcher = [str(Path(saved[1]).with_suffix(".py")), *saved[2:]]
                if detached_run_process.runs_command(pid, launcher):
                    return DispatchHoldsWorker("launcher is live")
        return ReleasedWorkerPass.STALE_ACTIVE
    if status in ("", "error", "refused"):
        return ReleasedWorkerPass.NO_PROMPT_DELIVERED
    if status in ("canceled", "interrupted"):
        return ReleasedWorkerPass.ENDED
    return DispatchHoldsWorker("launcher has not recorded a completed pass")


def stage_two_completion_id(dispatch_id: str) -> str:
    """Return the completion id for the second review stage."""
    return dispatch_id + "-2"


@dataclass(frozen=True)
class ParkWaitingPass:
    """Close an idle pane while its accepted pass waits only on live runs."""

    run: Path
    instance: str
    stage: str


class CloseEndedPane(Enum):
    CHECK = "use the normal closure rules"
    STOPPED_AWAITING_DONE = "also close a stopped worker pane whose pass waits only for its DONE line"


class LegacyPassCloseProof(Enum):
    DISPATCH_DONE = "require the dispatch DONE line"
    RESTART_REPLY = "accept a final reply before restart"


@dataclass(frozen=True)
class RestoredPassClose:
    run: Path
    role: WorkerRole


def _restored_pass_can_close(worker: OpenWorker | StoppedWorker | ClosedWorker, directory: Path,
                             switch: RestoredPassClose, record: staff.StaffSnapshot) -> bool:
    if (directory != switch.run or not is_test_kind(worker.row.kind)
            or (isinstance(worker, OpenWorker) and not worker.status.idle)):
        return False
    passed = worker_pass(worker.row, directory, record=record)
    delivery = pass_recorder.dispatch_delivery(passed)
    recovery = pass_recorder.object_dict(passed.get("assignment_recovery")) or {}
    if (passed.get("kind") != switch.role or passed.get("status") not in ("active", "refused")
            or not delivery.line or not delivery.completion_id
            or recovery.get("completion_id") != delivery.completion_id
            or pass_recorder.assignment_delivery_state(passed, delivery.completion_id)
            is not pass_recorder.AssignmentDeliveryState.ACCEPTED):
        return False
    handoff = worker_admission._restored_handoff(directory, worker.row.id)  # pyright: ignore[reportPrivateUsage]
    if not isinstance(handoff, worker_admission.CatchUpHandoff) or str(handoff.context) != recovery.get("catch_up_file"):
        return False
    hashes = pass_recorder.object_dict(recovery.get("artifact_hashes")) or {}
    try:
        return hashlib.sha256(handoff.context.read_bytes()).hexdigest() == hashes.get(str(handoff.context))
    except OSError:
        return False


def can_close(worker: OpenWorker | StoppedWorker | ClosedWorker, *,
              run: DispatchRun | HolderRun = HolderRun.CURRENT,
              lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE,
              park: ParkWaitingPass | CloseEndedPane = CloseEndedPane.CHECK,
              legacy_proof: LegacyPassCloseProof = LegacyPassCloseProof.DISPATCH_DONE,
              restored_switch: RestoredPassClose | None = None) -> CloseAllowed | Kept:
    record = staff.snapshot()
    parent = record.parent_of(worker.row)
    if parent is None:
        return Kept("worker parent is unavailable")
    if isinstance(park, ParkWaitingPass):
        if not isinstance(lock, WorkerLockHold) or not lock.owns(worker.row):
            return Kept("the worker lock is unavailable for parking")
        if not isinstance(worker, OpenWorker) or not worker.status.idle:
            return Kept("the worker pane is no longer idle")
        if worker_run(worker.row, record=record) != park.run:
            return Kept("the worker run changed before parking")
        return CloseAllowed()
    directory = run.directory if isinstance(run, DispatchRun) else worker_run(worker.row, record=record)
    state = worker_dispatch_state(worker.row, directory, lock)
    if isinstance(state, DispatchHoldsWorker):
        # The state reads live detached runs first, so this hold has no live run. A dead process sends no DONE.
        if (park is CloseEndedPane.STOPPED_AWAITING_DONE and isinstance(worker, StoppedWorker)
                and state.reason is CompletionRecovery.WAITING_ON_REPLY):
            return CloseAllowed()
        if (restored_switch is not None
                and state.reason in (CompletionRecovery.WAITING_ON_REPLY, "submitted pass awaits completion",
                                     "completion evidence is unavailable: no source transcript found")
                and _restored_pass_can_close(worker, directory, restored_switch, record)):
            return CloseAllowed()
        return Kept(state.reason)
    if isinstance(worker, ClosedWorker):
        return CloseAllowed()

    working = isinstance(worker, OpenWorker) and worker.status == herdr.AgentStatus.WORKING
    if isinstance(state, CompletedWorkerPass):
        passed = worker_pass(worker.row, directory)
        if pass_recorder.dispatch_delivery(passed).line:
            completion = recorded_completion_close(worker.row, directory, passed, worker_is_working=working)
        elif isinstance(worker, StoppedWorker):
            return CloseAllowed()
        elif legacy_proof is LegacyPassCloseProof.RESTART_REPLY and worker.status.idle and passed.get("status") == "completed":
            completion = _final_reply(worker.row)
        else:
            completion = _completed_turn(worker.row, state.dispatch_id)
    elif state is ReleasedWorkerPass.ENDED:
        passed = worker_pass(worker.row, directory)
        if passed.get("status") in ("canceled", "interrupted"):
            if isinstance(worker, OpenWorker) and not worker.status.idle:
                return Kept(f"agent state is {worker.status.value}")
            return CloseAllowed()
        hook = progress_history.hook_completion(passed)
        if isinstance(hook, progress_history.HookCompletion) and hook.outcome == "stopped":
            if isinstance(worker, OpenWorker) and not worker.status.idle:
                return Kept(f"agent state is {worker.status.value}")
            if hook.stopped_reply is progress_history.StoppedReplyDisposition.ENDED_WITHOUT_DONE:
                return CloseAllowed()
        delivery = progress_history.dispatch_delivery(passed)
        if delivery.line:
            completion = recorded_completion_close(worker.row, directory, passed, worker_is_working=working)
        elif isinstance(worker, StoppedWorker):
            return CloseAllowed()
        elif isinstance(hook, progress_history.HookCompletion) and hook.outcome in ("done", "late DONE"):
            completion = _completed_turn(worker.row, passed.get("instance_id"))
        else:
            return (CloseAllowed() if worker.status.idle else Kept(f"agent state is {worker.status.value}"))
    elif isinstance(worker, StoppedWorker):
        return CloseAllowed()
    else:
        return _final_reply(worker.row)
    if isinstance(worker, OpenWorker) and worker.status not in (herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE):
        if isinstance(completion, Kept):
            return Kept(f"agent state is {worker.status.value}")
    return completion


def role_launch_settings(role: WorkerRole, family: Literal["claude", "codex", "assigned"],
                         configuration: models_registry.LaunchModelConfiguration) -> models_registry.LaunchSettings:
    """Read the worker model settings from the launch configuration."""
    return models_registry.worker_launch_settings(role, family, configuration=configuration)


def launch_policy(role: WorkerRole, family: Literal["claude", "codex", "assigned"] = "assigned", *,
                  configuration: models_registry.LaunchModelConfiguration | None = None,
                  member: staff.StaffRow | None = None) -> LaunchPolicy:
    """Read the launch policy for the selected worker role and family."""
    from scripts.astra import design_roles
    configuration = models_registry.launch_snapshot() if configuration is None else configuration
    if member is not None and registry_rows.approved_role_form(configuration.text) and not role.startswith("astra-"):
        settings = models_registry.resolve_profile(
            "worker", member.name, "", member.id, role, configuration, kind=member.kind, requested_family=family).settings
    else:
        settings = role_launch_settings(role, family, configuration)
    sandbox = READ_ONLY_SANDBOX if role in REVIEW_ROLES else WORKER_SANDBOX
    if role == "astra-designer":
        sandbox = design_roles.DESIGNER_SANDBOX
    return _launch_policy(settings, sandbox, configuration, member=member, role=role)


def checked_role_policy(role: WorkerRole | WorkerRoleUnavailable,
                        family: Literal["claude", "codex", "assigned"] = "assigned", *,
                        configuration: models_registry.LaunchModelConfiguration | None = None,
                        member: staff.StaffRow | None = None,
                        ) -> CheckedRolePolicy | StartRefused:
    """Read the role policy or give the reason it cannot start a worker."""
    if isinstance(role, WorkerRoleUnavailable):
        return StartRefused(StartRefusal.ROLE_UNAVAILABLE, role.reason)
    if role not in staff.WORKER_ROLES:
        return StartRefused(StartRefusal.UNKNOWN_ROLE, str(role))
    try:
        return CheckedRolePolicy(role, launch_policy(role, family, configuration=configuration, member=member))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, f"{role}: {error}")


def checked_worker_policy(role: WorkerRole | WorkerRoleUnavailable, existing: staff.StaffRow | None, *,
                          configuration: models_registry.LaunchModelConfiguration | None = None
                          ) -> CheckedRolePolicy | StartRefused:
    """Use the saved launch policy if it still applies to this worker role."""
    saved = _checked_resume_policies.get({}).get(existing.current_session) if existing is not None else None
    return (saved if saved is not None and saved.role == role
            else checked_role_policy(role, configuration=configuration, member=existing))


def resume_launch_kind(role: WorkerRole | WorkerRoleUnavailable, existing: staff.StaffRow | None, *,
                       configuration: models_registry.LaunchModelConfiguration | None = None
                       ) -> Literal["claude", "codex"] | None:
    checked = checked_worker_policy(role, existing, configuration=configuration)
    return checked.launch.settings.kind if isinstance(checked, CheckedRolePolicy) else None


def bind_worker_launch(record: staff.StaffSnapshot, owner: staff.StaffRow, name: WorkerName, role: WorkerRole,
                       policy: LaunchPolicy | UseRolePolicy = UseRolePolicy.CURRENT, *,
                       model_override: Callable[[models_registry.LaunchSettings], models_registry.LaunchSettings] | None = None,
                       configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                       models_registry.FRESH_LAUNCH_CONFIGURATION,
                       ) -> WorkerLaunchBinding | BaseWorkerLaunch | StartRefused:
    if role.startswith("astra-"):
        return BaseWorkerLaunch.LEGACY
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.launch_snapshot()
        if not models_registry.roles_configured(configuration):
            return BaseWorkerLaunch.LEGACY
        row = worker_admission.find_worker(record, owner.id, name.value)
        if row is not None:
            settings = models_registry.resolve_profile(role, row.name, owner.name, row.id, "", configuration, kind=row.kind).settings
        else:
            settings = role_launch_settings(role, "assigned", configuration)
        if model_override is not None:
            settings = model_override(settings)
        configured = _configured_worker_profile(row, settings, test_role=is_test_kind(owner.kind))
        if configured.account.tool != settings.kind:
            raise ValueError("the worker launch family changed")
        if isinstance(policy, UseRolePolicy):
            sandbox = READ_ONLY_SANDBOX if role in REVIEW_ROLES else WORKER_SANDBOX
            policy = _launch_policy(settings, sandbox, configuration, member=row, role=role)
        elif registry_rows.approved_role_form(configuration.text):
            resolved = _launch_policy(settings, policy.sandbox, configuration, member=row, role=role)
            policy = replace(policy, compact_window=resolved.compact_window)
        policy = replace(policy, settings=settings, configuration=configuration)
        slot = worker_admission.ExistingWorkerSlot(row) if row is not None else worker_admission.NewWorkerSlot()
        bound = WorkerLaunchBinding(owner.id, name, role, slot, policy, configuration, configured)
        if (receipt := os.environ.get(WORKER_LAUNCH_BINDING_ENV)) and receipt != bound.receipt():
            raise ValueError("the selected worker launch changed before admission")
        return bound
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, f"{name.value}: {error}")


def _configured_worker_profile(row: staff.StaffRow | None,
                               settings: models_registry.LaunchSettings, *,
                               local_only: bool = False, test_role: bool = False) -> member_launch.ConfiguredLaunch:
    if row is None and test_role:
        group = "workers" if settings.kind == "codex" else "showrunners"
        pin = moves.test_member_account(group)
        return member_launch.ConfiguredLaunch(pin, member_launch.ModelId(settings.model),
                                              member_launch.Effort(settings.effort))
    if row is not None:
        group = "workers" if settings.kind == "codex" else "showrunners"
        test_pin = development_roles.is_test_kind(row.kind)
        if local_only:
            if not role_map.is_role_map_host():
                raise ValueError(f"{row.id}: worker account pins are unavailable locally")
        pin = moves.member_pin(row.id, group, test_pin=test_pin)
        if isinstance(pin, note_file.NumberedAccountLabel):
            return member_launch.ConfiguredLaunch(pin, member_launch.ModelId(settings.model),
                                                  member_launch.Effort(settings.effort))
    return member_launch._launch_settings(  # pyright: ignore[reportPrivateUsage]
        settings, role_map.read_role_map(), "showrunners", claude_worker=True)


def _worker_profile_for_preview(row: staff.StaffRow | None,
                               settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
    """Resolve a worker profile from local account data."""
    if row is not None and is_test_kind(row.kind):
        row = None
    with role_map.stored_role_map():
        return _configured_worker_profile(row, settings, local_only=True)


def _claude_member_pin_for_preview(row: staff.StaffRow) -> str:
    """Read the Claude member pin from local data."""
    if is_test_kind(row.kind):
        return ""
    if not role_map.is_role_map_host():
        raise ValueError(f"{row.id}: member account pins are unavailable locally")
    pin = moves.member_pin(row.id, moves.member_group(row), test_pin=False)
    return pin.label if isinstance(pin, note_file.NumberedAccountLabel) else ""


def parked_launch_policy(row: staff.StaffRow, passed: dict[str, object]
                         ) -> LaunchPolicy | progress_history.ParkedLaunchUnavailable:
    """Use the saved policy only for the same native conversation."""
    from scripts.direct import progress_history

    saved = progress_history.parked_worker_launch(passed)
    backend = staff.backend(row)
    if (isinstance(saved, progress_history.ParkedLaunchUnavailable)
            or isinstance(backend, staff.BackendUnavailable) or saved.family != backend.family
            or saved.thread != row.current_session):
        return progress_history.ParkedLaunchUnavailable.MISSING
    settings = models_registry.LaunchSettings(saved.family, saved.model, saved.effort, saved.service_tier)
    return replace(_launch_policy(settings, saved.sandbox, member=row), permission=saved.permission)


def astra_review_policy(model: str, effort: str) -> LaunchPolicy:
    """Use the supplied review settings with fixed read-only Codex access."""
    settings = models_registry.LaunchSettings("codex", model, effort, "")
    return LaunchPolicy(settings, READ_ONLY_SANDBOX, "plan", ())


def worker_policy(settings: models_registry.LaunchSettings) -> LaunchPolicy:
    """Use the worker's file permissions with the supplied model settings."""
    return _launch_policy(settings, WORKER_SANDBOX)


def _launch_policy(settings: models_registry.LaunchSettings, sandbox: str,
                   configuration: models_registry.LaunchModelConfiguration | None = None, *,
                   member: staff.StaffRow | None = None, role: str = "") -> LaunchPolicy:
    permission = "plan" if sandbox == READ_ONLY_SANDBOX else "bypassPermissions"
    if settings.kind == "codex":
        return LaunchPolicy(settings, sandbox, permission, ())
    configuration = models_registry.optional_launch_snapshot() if configuration is None else configuration
    window = models_registry.compact_window_arguments(
        "worker", configuration=configuration, member=member, worker_kind=role)
    return LaunchPolicy(settings, sandbox, permission, tuple(window), configuration)


def turn_end_command() -> list[str]:
    """Build the shared turn handler command for the Claude launch settings."""
    scripts = Path(__file__).resolve().parents[1]
    return [str(scripts / "lib/py"), str(scripts / "herdr/turn_end.py")]


def _turn_end_arguments(kind: Literal["codex", "claude"]) -> list[str]:
    if kind == "codex":
        return []
    hooks = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": shlex.join(turn_end_command()), "async": True}]}]}}
    return ["--settings", json.dumps(hooks, separators=(",", ":"))]


def _policy_arguments(policy: LaunchPolicy) -> list[str]:
    settings = policy.settings
    if settings.kind == "codex":
        return member_launch.codex_command(settings=settings, sandbox=policy.sandbox).arguments[1:]
    arguments = ["--model", settings.model, "--permission-mode", policy.permission]
    if not settings.effort or settings.effort == "unset":
        raise ValueError("a Claude worker launch requires effort")
    arguments += ["--effort", settings.effort]
    arguments += policy.compact_window
    if policy.tools is ToolAccess.SHOWRUNNER_REVIEW:
        arguments += CLAUDE_REVIEW_ARGUMENTS
    elif policy.tools is ToolAccess.DOCUMENT_REVIEW:
        return arguments + _turn_end_arguments(settings.kind) + list(CLAUDE_REVIEW_ARGUMENTS)
    elif policy.tools is ToolAccess.BOUND_DESIGN:
        return arguments + _turn_end_arguments(settings.kind) + list(CLAUDE_DESIGN_ARGUMENTS)
    return arguments + _turn_end_arguments(settings.kind)


def _claude_worker_settings(settings: models_registry.LaunchSettings,
                            preferred: pane_record.ClaudeTurnSettings | pane_record.NoClaudeTurn
                            | pane_record.ClaudeResumeSettings) -> models_registry.LaunchSettings:
    resume = pane_record.claude_resume_settings(preferred,
        fallback=pane_record.ClaudeResumeSettings(settings.model, settings.effort))
    return settings._replace(model=resume.model, effort=resume.effort)


def kept_settings(settings: models_registry.LaunchSettings, arguments: Sequence[str]) -> models_registry.LaunchSettings:
    """Keep the saved launch settings and use the role for missing Claude flags."""
    if settings.kind == "claude":
        saved = pane_record.parse_claude_flags(arguments).values
        return _claude_worker_settings(settings, pane_record.ClaudeResumeSettings(
            saved.get("--model", ""), saved.get("--effort", "")))
    recorded = {"--model": "", "--effort": "", "model_reasoning_effort": "", "service_tier": ""}
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            break
        flag, value = herdr.codex_option(argument, remaining, extra_value_options=("--effort",))
        if flag not in {"--model", "-m", "--effort", "-c", "--config"}:
            continue
        if flag in {"-c", "--config"}:
            name, _, setting = value.partition("=")
            name = name.strip()
        else:
            name, setting = "--model" if flag == "-m" else flag, value
        if name in recorded:
            recorded[name] = setting.strip().strip('"').strip("'")
    if not recorded["--model"]:
        return settings
    return settings._replace(model=recorded["--model"], effort=recorded["--effort"] or recorded["model_reasoning_effort"],
                             service_tier=recorded["service_tier"])


def launch_arguments(policy: LaunchPolicy, identity: str, directory: Path | str) -> list[str]:
    if policy.settings.kind == "codex":
        return member_launch.codex_command(operation="resume" if identity else "start", identity=identity,
            settings=policy.settings, sandbox=policy.sandbox, trust_folder=directory).arguments
    launch = ["--resume", identity] if identity else []
    return launch + _policy_arguments(policy)


def _read_launch_role_map() -> role_map.RoleMap:
    """Read the account routes without updating the cache."""
    from scripts.accounts import accounts

    if role_map.is_role_map_host():
        return accounts.read_role_map()
    try:
        return role_map.decode_role_map(role_map.ssh_role_map(("role-map-read",)))
    except (OSError, ValueError, subprocess.SubprocessError):
        with role_map.stored_role_map():
            return accounts.read_role_map()


def _configured_claude_label(now: datetime, *, workers: bool, caller_home: Path | None = None,
                             local_only: bool = False) -> str:
    """Read the Claude account that the launcher will use."""
    from scripts.accounts import accounts
    from scripts.whoami import account as account_reader, agent_accounts

    read_routes = role_map.read_role_map if local_only else _read_launch_role_map
    routes = read_routes() if workers else None
    if routes is not None:
        target = routes.workers_claude
        if isinstance(target, role_map.NamedWorkersClaudeAccount) and now < target.until:
            return target.label
    if caller_home is None and (configured := os.environ.get("CLAUDE_CONFIG_DIR")):
        caller_home = Path(configured).expanduser()
    if caller_home is not None:
        identity = accounts.account_identity(caller_home)
        return identity.label if isinstance(identity, agent_accounts.NumberedAccount) else ""
    if account_reader.claude_account(accounts.main_config_dir()) is not None:
        return accounts.home_account_label("claude")
    with role_map.supplied_role_map(routes if routes is not None else read_routes()):
        return accounts.role_account("showrunner").label


def _worker_hold_claude_label_for_preview(director: staff.StaffRow | None, now: datetime) -> str:
    """Read the legacy hold account from local data."""
    home = director.home.path if director is not None and isinstance(director.home, staff.SessionHome) else None
    with role_map.stored_role_map():
        return _configured_claude_label(now, workers=True, caller_home=home, local_only=True)


class _MigrationWorkerAccounts(NamedTuple):
    worker_profile: Callable[[staff.StaffRow | None, models_registry.LaunchSettings], member_launch.ConfiguredLaunch]
    claude_hold_label: Callable[[staff.StaffRow | None, datetime], str]
    claude_member_pin: Callable[[staff.StaffRow], str]


_migration_worker_accounts = _MigrationWorkerAccounts(
    _worker_profile_for_preview, _worker_hold_claude_label_for_preview, _claude_member_pin_for_preview)


def start_hold(
    launch_kind: Callable[[], Literal["claude", "codex"] | None],
    account: ConfiguredWorkerAccount | DestinationWorkerAccount | accounts.AccountSelection
             = ConfiguredWorkerAccount.CURRENT,
    *,
    claude_workers: Callable[[], bool] = lambda: True,
) -> hold_registry.Hold | None:
    """Resolve the launch account only when an account hold can apply."""
    now = datetime.now(timezone.utc)
    active = hold_registry.in_force(now)
    if not active:
        return None
    if universal := next((hold for hold in active if hold.scope == "workers"), None):
        return universal
    kind = launch_kind()
    if kind is None:
        return None
    label = ""
    if any(hold.scope.startswith("account:") for hold in active):
        from scripts.accounts import accounts

        try:
            if isinstance(account, DestinationWorkerAccount):
                label = note_file.canonical_label(account.label)
            elif ((kind == "codex" and isinstance(account, accounts.CodexWorkersAccount))
                    or (kind == "claude" and isinstance(account, accounts.NamedAccount))):
                label = account.label
            elif kind == "codex":
                with role_map.supplied_role_map(_read_launch_role_map()):
                    label = accounts.role_account("workers").label
            else:
                label = _configured_claude_label(now, workers=claude_workers())
        except (OSError, ValueError):
            # The launcher reports an account selection failure.
            pass
    return hold_registry.blocking(kind, label, datetime.now(timezone.utc))


def launch_environment(policy: LaunchPolicy, account: ConfiguredWorkerAccount | DestinationWorkerAccount | accounts.AccountSelection,
                         resume: bool) -> dict[str, str] | StartRefused:
    from scripts.accounts import accounts
    from scripts.whoami import account as account_reader, agent_accounts
    try:
        if policy.settings.kind == "codex":
            if isinstance(account, accounts.CodexWorkersAccount):
                return member_launch.codex_command(codex_home=account.home).environment
        elif isinstance(account, accounts.NamedAccount):
            return account_reader.named_account_environment(account.dir)
        if isinstance(account, (accounts.CodexWorkersAccount, accounts.NamedAccount)):
            family = "codex" if isinstance(account, accounts.CodexWorkersAccount) else "claude"
            print(f"anomaly: {account.label}: account family {family} does not match the {policy.settings.kind} worker; "
                  + "using the configured account", file=sys.stderr)
            account = ConfiguredWorkerAccount.CURRENT
        if policy.settings.kind == "codex":
            selected = (agent_accounts.codex_account_home(account.label) if isinstance(account, DestinationWorkerAccount)
                        else accounts.role_account("workers"))
            if isinstance(selected, agent_accounts.CodexSetupHome):
                return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE, f"{selected.label}: account is not ready")
            return member_launch.codex_command(codex_home=selected.home).environment
        if isinstance(account, DestinationWorkerAccount):
            readiness = accounts.account_directory_readiness(account.label)
            if not isinstance(readiness, accounts.AccountDirectoryReady):
                return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE, "; ".join(readiness.problems))
            selected_claude = accounts.prepare_claude_launch(account.label, resume=resume)
            return selected_claude.variables
        selected_claude_account = accounts.account_for_unscoped_launch(os.environ, workers=True)
        return (account_reader.named_account_environment(selected_claude_account.dir)
                if isinstance(selected_claude_account, accounts.NamedAccount) else {})
    except (OSError, ValueError) as error:
        return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE, str(error))


def _argument_values(arguments: Sequence[str], flags: frozenset[str]) -> list[str]:
    values: list[str] = []
    for index, argument in enumerate(arguments):
        flag, equals, value = argument.partition("=")
        if flag in flags:
            values.append(value if equals else arguments[index + 1] if index + 1 < len(arguments) else "")
    return values


def _designer_read_command(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./+%:=@,' \"-]+", value):
        return False
    try:
        words = shlex.split(value)
    except ValueError:
        return False
    return bool(words and words[0] in {"pwd", "ls", "cat", "head", "tail", "wc"})


def native_role_tool_denial(payload: dict[str, object], family: Literal["claude", "codex"]) -> str:
    """Check tool access for a held design role before the native tool runs."""
    role = os.environ.get(DESIGN_ROLE_ENV)
    if role is None:
        return "The held design role is unproved."
    tool = payload.get("tool_name")
    if tool in ("Read", "Grep", "Glob", "read_file", "list_dir", "grep_files"):
        return ""
    raw = payload.get("tool_input")
    fields = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    if role == "reviewer":
        if family == "codex" and tool == "Bash" and _designer_read_command(fields.get("command")):
            return ""
        return "This reviewer can only read files."
    if role != "designer":
        return "The held design role is unproved."
    if family == "codex":
        command = fields.get("command")
        if tool == "Bash" and _designer_read_command(command):
            return ""
        paths = phase_reservation.patch_paths(command) if tool == "apply_patch" and isinstance(command, str) else []
    else:
        path = fields.get("file_path")
        paths = [path] if tool in ("Edit", "Write") and isinstance(path, str) and path else []
    cwd = payload.get("cwd")
    if not paths or not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return "Use file reads or edit only the named plan files."
    from scripts.astra import design_roles

    try:
        _ = design_roles.check_patch(os.environ[DESIGN_ID_ENV], int(os.environ[DESIGN_GENERATION_ENV]), Path(cwd), paths)
        for path in paths:
            target = Path(cwd) / path
            if target.is_symlink() or (target.exists() and target.stat().st_nlink != 1):
                return f"A plan file cannot share its contents through a link. {path}"
    except (KeyError, ValueError, OSError) as error:
        return f"The design edit is outside the current binding. {error}"
    return ""


def _claude_read_only(arguments: Sequence[str]) -> bool:
    refused = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--allowedTools",
               "--allowed-tools", "--plugin-dir", "--add-dir"}
    return (not any(arg.partition("=")[0] in refused for arg in arguments)
            and _argument_values(arguments, frozenset({"--permission-mode"})) == ["plan"]
            and _argument_values(arguments, frozenset({"--tools"})) == [CLAUDE_REVIEW_TOOLS]
            and _argument_values(arguments, frozenset({"--mcp-config"})) == [CLAUDE_REVIEW_MCP]
            and "--strict-mcp-config" in arguments)


def _codex_read_only(arguments: Sequence[str], *, directory: Path | None = None) -> bool:
    if any(arg.partition("=")[0] in ("--yolo", "--dangerously-bypass-approvals-and-sandbox", "--full-auto")
           for arg in arguments):
        return False
    if _argument_values(arguments, frozenset({"--sandbox", "-s"})) != [READ_ONLY_SANDBOX]:
        return False
    if _argument_values(arguments, frozenset({"--ask-for-approval", "-a"})) != ["never"]:
        return False
    other_settings = [setting for setting in _argument_values(arguments, frozenset({"-c", "--config"}))
                      if setting.partition("=")[0].strip() not in
                      ("model_reasoning_effort", "notice.hide_rate_limit_model_nudge", "service_tier")]
    return not other_settings or (directory is not None and other_settings == [trust_config(directory)])


def require_review_process(client: herdr.Herdr, pane: str, paths: EnrolledPaths) -> None:
    """Prove the running worker uses the review tools in main."""
    info = herdr.json_object(client.result("pane", "process-info", "--pane", pane).get("process_info"), "review launch")
    owner = herdr.foreground_pane_owner(info)
    if not isinstance(owner, (herdr.ProvedCodexForeground, herdr.ProvedClaudeForeground)):
        raise ValueError("the running showrunner review process is unproved")
    if not isinstance(owner.cwd, str) or Path(owner.cwd).resolve() != paths.main:
        raise ValueError("the retained showrunner worker does not run in main")
    actual = owner.arguments
    if isinstance(owner, herdr.ProvedCodexForeground):
        if _codex_read_only(actual, directory=paths.main):
            return
    elif _claude_read_only(actual):
        return
    raise ValueError("the retained showrunner worker does not have the read-only review policy")


@dataclass(frozen=True)
class RetainedWorkerToolPolicy:
    arguments: list[str]


def _live_policy(worker: OpenWorker, policy: LaunchPolicy, client: herdr.Herdr, *,
                 same_role: bool) -> RetainedWorkerToolPolicy | Literal[False] | UncertainWorker:
    try:
        info = herdr.json_object(client.result("pane", "process-info", "--pane", worker.pane).get("process_info"), "worker launch policy")
        owner = herdr.foreground_pane_owner(info)
        if isinstance(owner, (herdr.NoForegroundAgent, herdr.UnprovedForegroundOwner)) or owner.kind != policy.settings.kind:
            return _uncertain(worker.row, "running launch policy is unproved")
        expected = _policy_arguments(policy)
        actual = owner.arguments
        if policy.tools is ToolAccess.DOCUMENT_REVIEW:
            directory = Path(owner.cwd) if isinstance(owner.cwd, str) and Path(owner.cwd).is_absolute() else None
            if not (_codex_read_only(actual, directory=directory) if policy.settings.kind == "codex"
                    else _claude_read_only(actual)):
                return False
        required = ("--model", "--sandbox", "--ask-for-approval") if policy.settings.kind == "codex" else ("--model", "--permission-mode")
        if any(flag not in actual for flag in required):
            return _uncertain(worker.row, "running launch policy is incomplete")
        pairs = [actual[pos:pos + 2] for pos in range(len(actual) - 1)]
        same_permissions = (["--sandbox", policy.sandbox] in pairs and ["--ask-for-approval", "never"] in pairs
                            if policy.settings.kind == "codex" else ["--permission-mode", policy.permission] in pairs)
        if same_permissions and same_role and policy.tools is not ToolAccess.BOUND_DESIGN:
            hook_arguments = _turn_end_arguments(policy.settings.kind)
            return RetainedWorkerToolPolicy(actual) if not hook_arguments or hook_arguments in pairs else False
        if policy.settings.kind == "claude" and ["--model", policy.settings.model] not in pairs:
            launched = herdr.read_foreground_pane_owner(owner, {})
            expected = models_registry.claude_arguments(expected, launched.environment)
        actual_options = pairs + [actual[-1:]] if policy.tools is ToolAccess.BOUND_DESIGN else pairs
        if all(expected[index:index + 2] in actual_options for index in range(0, len(expected), 2)):
            return RetainedWorkerToolPolicy(actual)
        return False
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        return _uncertain(worker.row, f"running launch policy is unproved: {error}")


def _claude_role_config(environment: dict[str, str], cwd: Path) -> Path:
    home = Path(environment["HOME"])
    account = Path(environment.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    settings = account / "settings.json"
    managed = (Path("/Library/Application Support/ClaudeCode") if sys.platform == "darwin"
               else Path("/etc/claude-code")) / "managed-settings.json"
    command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/hooks/codex_hooks.py" role-tool claude'
    registered = False
    for path in (settings, cwd / ".claude/settings.json", cwd / ".claude/settings.local.json", managed):
        try:
            config = herdr.json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))), str(path))
        except FileNotFoundError:
            continue
        if config.get("disableAllHooks") is True:
            raise ValueError(f"{path} disables native hooks")
        if config.get("allowManagedHooksOnly") is True:
            raise ValueError(f"{path} allows only managed native hooks")
        settings_env = herdr.json_object(config.get("env", {}), str(path))
        for key in ("HOME", "PATH", "CLAUDE_CONFIG_DIR", DESIGN_ROLE_ENV, DESIGN_ID_ENV, DESIGN_GENERATION_ENV):
            if key in settings_env and settings_env[key] != environment.get(key):
                raise ValueError(f"{path} changes {key} for the native hook")
        if path != settings:
            continue
        hooks = herdr.json_object(config.get("hooks", {}), str(path))
        groups = hooks.get("PreToolUse", [])
        if not isinstance(groups, list):
            raise ValueError(f"{path} has invalid PreToolUse hooks")
        for entry in cast(list[object], groups):
            group = herdr.json_object(entry, str(path))
            handlers = group.get("hooks", [])
            if group.get("matcher") == "*" and isinstance(handlers, list):
                registered |= any(herdr.json_object(handler, str(path)).get("command") == command
                                  for handler in cast(list[object], handlers))
    if not registered:
        raise ValueError(f"{settings} lacks the native role hook")
    return settings


@dataclass(frozen=True)
class DesignLaunchCapabilities:
    environment: Mapping[str, str]
    arguments: tuple[str, ...]


def _private_design_identity(claim: staff.DesignWorkerClaim) -> dict[str, str]:
    from scripts.astra import design_roles

    root = Path(os.environ[design_roles.PRIVATE_DESIGN_ROOT_ENV]).resolve()
    state = design_roles.state_root().resolve()
    if not design_roles.design_directory(claim.design_id).resolve().is_relative_to(root):
        raise ValueError("the held role is outside the private test root")
    return {DESIGN_ID_ENV: claim.design_id, DESIGN_ROLE_ENV: claim.role, design_roles.PRIVATE_DESIGN_ROOT_ENV: str(root),
            "DESIGN_ROLES_STATE": str(state)}


def _private_design_generation(claim: staff.DesignWorkerClaim) -> str:
    from scripts.astra import design_roles

    design = design_roles.read_design(claim.design_id)
    if claim.role == "designer" and not isinstance(design.binding, design_roles.DesignBoundToPhase):
        raise ValueError("the designer has no current plan binding")
    return str(design.placement.generation)


def _design_launch_capabilities(policy: LaunchPolicy, environment: dict[str, str], cwd: Path,
                                role_environment: dict[str, str], arguments: Sequence[str]) -> DesignLaunchCapabilities:
    from scripts.astra.design_roles import PRIVATE_DESIGN_ROOT_ENV

    if any(environment.get(key) != value for key, value in role_environment.items()):
        raise ValueError("the launch environment changed the held role identity")
    home = Path(environment["HOME"])
    root = Path(role_environment[PRIVATE_DESIGN_ROOT_ENV])
    account_key = "CLAUDE_CONFIG_DIR" if policy.settings.kind == "claude" else "CODEX_HOME"
    account = Path(environment[account_key])
    if not all(path.resolve().is_relative_to(root) for path in (home, account, cwd)):
        raise ValueError("the launch uses a path outside the private test root")
    installed = home / ".claude/scripts"
    if not os.access(installed / "lib/py", os.X_OK) or not (installed / "hooks/codex_hooks.py").is_file():
        raise ValueError("the private account lacks the native role hook command")
    reviewer = role_environment[DESIGN_ROLE_ENV] == "reviewer"
    if policy.settings.kind == "claude":
        _ = _claude_role_config(environment, cwd)
        if reviewer and not _claude_read_only(arguments):
            raise ValueError("the launch does not give the reviewer read-only tools")
        if not reviewer and _argument_values(arguments, frozenset({"--tools"})) != ["Read,Grep,Glob,Edit,Write"]:
            raise ValueError("the launch does not give the designer the required tools")
    else:
        if reviewer and not _codex_read_only(arguments, directory=cwd):
            raise ValueError("the launch does not give the reviewer a read-only sandbox")
        result = subprocess.run([installed / "lib/py", installed / "hooks/codex_hooks.py", "check",
                                 "--private-role-home", str(account), "--check-workspace"],
                                cwd=cwd, env=environment, capture_output=True, text=True, check=False, timeout=70)
        if result.returncode or "role-tool codex hook: trusted" not in result.stdout.splitlines():
            raise ValueError(f"{account}: the native role hook is untrusted. {result.stderr.strip()}")
    return DesignLaunchCapabilities(environment, tuple(arguments))


def _private_client_environment(prepared: herdr.PreparedAgentEnvironment,
                                configured: member_launch.ConfiguredLaunch) -> dict[str, str]:
    from scripts.accounts import accounts

    environment = {**prepared.env, "PYTHONPATH": startup_pythonpath(prepared.env.get("PYTHONPATH", ""))}
    prepared = replace(prepared, env=environment)
    if configured.account.tool == "codex":
        prepared = herdr.codex_environment(prepared)
    return ({key: value for key, value in prepared.env.items() if key not in accounts.ACCOUNT_LAUNCH_VARIABLES}
            | accounts.configured_launch_environment(configured))


def _interrupted_pane(parent: staff.StaffRow, name: str, evidence: PaneEvidence,
                      client: herdr.Herdr) -> Mapping[str, object] | herdr.NoPane | StartRefused | UncertainWorker | ProcessUnknownWorker:
    """Recover an interrupted start only when no record or native staff owner claims its pane."""
    parents = evidence.scan.found.get(parent.id, [])
    tab = _text(parents[0], "tab_id") if len(parents) == 1 else ""
    if not tab:
        return herdr.NoPane(name)
    try:
        records = pane_launch.read_strict(pane_launch.record_directory() / f"{client.session}.json")
        record = staff.snapshot()
        references = pane_launch.named_references(name, record, records) | pane_launch.named_references(
            agent_name(parent, name), record, records)
        for reference in references:
            if isinstance(reference, pane_launch.StaffLaunchReference):
                continue
            matches = pane_launch.reference_panes(reference, record, client, records,
                evidence=pane_launch.NativePaneEvidence(evidence.panes, evidence.scan))
            candidates = [pane for pane in matches if _text(pane, "tab_id") == tab
                          and (not (identities := pane_launch.native_sessions(client, pane))
                               or reference.session in identities)]
            selected = selected_pane(evidence.panes, candidates, name)
            if not isinstance(selected, herdr.NoPane):
                return selected
        # Interrupted worker starts use names only before a native identity and launch record exist.
        for label in (agent_name(parent, name), name):
            candidates = [pane for pane in evidence.panes
                if _text(pane, "tab_id") == tab and pane.get("label") == label
                and _text(pane, "pane_id") not in records]
            pending: list[Mapping[str, object]] = []
            for pane in candidates:
                if any(pane in found for found in evidence.scan.found.values()):
                    return StartRefused(StartRefusal.PANE_NOT_AT_SHELL, "recovery pane holds another live staff session")
                try:
                    identities = pane_launch.native_sessions(client, pane)
                except (herdr.CodexPaneStarting, herdr.CodexSessionPending):
                    identities = set[str]()
                except (herdr_types.HerdrFailure, OSError, ValueError) as error:
                    return ProcessUnknownWorker(parent, _text(pane, "pane_id"), _text(pane, "terminal_id"), str(error))
                if not identities:
                    pending.append(pane)
            selected = selected_pane(evidence.panes, pending, name)
            if not isinstance(selected, herdr.NoPane):
                return selected
    except (herdr_types.HerdrFailure, OSError, ValueError) as error:
        return _uncertain(parent, str(error))
    return herdr.NoPane(name)


def _parent_split(pane: str, ratio: float, label: str) -> herdr.SplitPane:
    return herdr.SplitPane(pane, "right", ratio, label)


def _destination(parent: staff.StaffRow, name: str, evidence: PaneEvidence,
                 client: herdr.Herdr) -> herdr.SplitPane | herdr.ExistingPane | StartRefused | UncertainWorker | ProcessUnknownWorker:
    parents = evidence.scan.found.get(parent.id, [])
    if len(parents) != 1:
        return _uncertain(parent, "parent pane is unavailable or duplicated")
    parent_pane = parents[0]
    tab = _text(parent_pane, "tab_id")
    label = agent_name(parent, name)
    pane = _interrupted_pane(parent, name, evidence, client)
    if isinstance(pane, (StartRefused, UncertainWorker, ProcessUnknownWorker)):
        return pane
    if not isinstance(pane, herdr.NoPane):
        identity, terminal = str(pane["pane_id"]), str(pane["terminal_id"])
        if not isinstance(client.pane_activity(identity), herdr.PaneAtShell):
            reason = next((_worker_reuse_reason(item) for item in evidence.scan.unknown if item.pane == identity
                           and (item.codex_identity_pending or not (item.starting or item.changing))),
                          "interrupted recovery pane is live")
            return StartRefused(StartRefusal.PANE_NOT_AT_SHELL, reason)
        return herdr.ExistingPane(identity, terminal)
    ratio = conf.read("direct").number("worker_split_ratio")
    workers = {item.pane for item in evidence.states if isinstance(item, (OpenWorker, StoppedWorker))
               and any(_text(pane, "pane_id") == item.pane and _text(pane, "tab_id") == tab for pane in evidence.panes)}
    workers.update(_text(pane, "pane_id") for pane in evidence.panes
                   if _text(pane, "terminal_id") in evidence.layout_terminals and _text(pane, "tab_id") == tab)
    if not workers:
        return _parent_split(_text(parent_pane, "pane_id"), ratio, label)
    layout = herdr.json_object(client.socket_request("layout.export", tab_id=tab).get("layout"), "worker layout")
    nodes = [layout.get("root")]
    ordered: list[str] = []
    parent_in_layout = False
    while nodes:
        node = herdr.json_object(nodes.pop(), "layout node")
        if node.get("type") == "pane":
            pane = _text(node, "pane_id")
            parent_in_layout = parent_in_layout or pane == _text(parent_pane, "pane_id")
            if pane in workers:
                ordered.append(pane)
        else:
            nodes.extend((node.get("second"), node.get("first")))
    if not ordered:
        if parent_in_layout:
            return _parent_split(_text(parent_pane, "pane_id"), ratio, label)
        return _uncertain(parent, "worker panes are absent from the split tree")
    return herdr.SplitPane(ordered[-1], "down", ratio, label)


def open_pass_phase(passed: dict[str, object]) -> str:
    """Read the phase named by an open pass."""
    if passed.get("status") not in ("active", "refused"):
        return ""
    return pass_recorder.string((pass_recorder.object_dict(passed.get("phase")) or {}).get("id"))


def _worker_phase(state: dict[str, object], owner: staff.StaffRow, row: staff.StaffRow | None, run: Path,
                  record: staff.StaffSnapshot) -> str:
    """Prefer the open pass to the open phase list and the saved launch."""
    if row is not None:
        passed = max((item for item in _worker_passes_in(row, state, record) if open_pass_phase(item)),
                     key=_pass_started_at, default=None)
        if passed is not None:
            return open_pass_phase(passed)
    phases = recorder_state.open_phase_ids(state)
    if len(phases) == 1:
        return phases[0]
    if row is not None and phases:
        launch = pane_launch.newest_publication(pane_launch.record_directory(), (row.id, row.current_session))
        if launch is not None:
            saved = launch.entry["environment"].get(phase_reservation.SESSION_ENVIRONMENT)
            return next((phase for phase in phases
                         if saved and phase_reservation.phase_session_for_owner(owner, run, phase) == saved), "")
    return ""


def matches_phase_work_name(client: herdr.Herdr, worker: OpenWorker, owner: staff.StaffRow, run: Path,
                            phase: str) -> bool | AdmissionRefused | UncertainWorker:
    """Compare the live work name with the unit's record for the phase."""
    try:
        expected = phase_reservation.phase_session_for_owner(owner, run, phase)
    except (OSError, ValueError) as error:
        return AdmissionRefused(str(error))
    backend = staff.backend(worker.row)
    kind = pane_launch.native_kind(worker.row) if isinstance(backend, staff.BackendUnavailable) else backend.family
    if not kind:
        return _uncertain(worker.row, "the worker backend is unavailable before dispatch")
    try:
        pane = client.pane_row(worker.pane)
        if isinstance(pane, herdr.NoPane) or pane.get("terminal_id") != worker.terminal:
            return _uncertain(worker.row, "the worker terminal changed before dispatch")
        launched = client.native_pane_process(worker.pane, kind, herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=pane)
        if launched.current_identity != worker.row.current_session:
            return _uncertain(worker.row, "the worker conversation changed before dispatch")
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        return _uncertain(worker.row, f"running launch environment is unproved: {error}")
    return launched.environment.get(phase_reservation.SESSION_ENVIRONMENT, "") == expected


def profile_worker_berth_environment(row: staff.StaffRow, record: staff.StaffSnapshot, run: Path) -> dict[str, str]:
    """Keep the assigned work name when a worker changes family."""
    owner = record.parent_of(row)
    if owner is None or (owner.kind not in ("unit", "test_unit", "test_showrunner")):
        return {}
    phase = _worker_phase(unit_runs.read_run_fields(run), owner, row, run, record)
    key = phase_reservation.phase_session_for_owner(owner, run, phase) if phase else ""
    if not key:
        return {}
    environment = {"UNIT_RUN_DIR": str(run), phase_reservation.SESSION_ENVIRONMENT: key}
    if (is_test_kind(row.kind)
            and phase_reservation.retained_phase_environment(owner).get("UNIT_RUN_DIR") == str(run)):
        environment[BOUND_PHASE_ENVIRONMENT] = "1"
    return environment


@herdr.pane_evidence_run()
def start_or_resume(parent: StaffId, name: WorkerName, role: WorkerRole | WorkerRoleUnavailable, *,
                    account: ConfiguredWorkerAccount | DestinationWorkerAccount | accounts.AccountSelection = ConfiguredWorkerAccount.CURRENT,
                    lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE,
                    policy: UseRolePolicy | LaunchPolicy = UseRolePolicy.CURRENT, runs: dict[str, list[str]] | None = None,
                    dispatch_run: DispatchRun | HolderRun = HolderRun.CURRENT,
                    codex: herdr.CodexConversations | herdr.CodexLaunchRead = herdr.CodexLaunchRead.CURRENT,
                    selection: SelectedWorkerRows | Literal["by_name"] = "by_name",
                    phase: str | None = None,
                    design_claim: staff.DesignWorkerClaim | staff.NoDesignWorkerClaim = staff.NO_DESIGN_WORKER_CLAIM,
                    binding: WorkerLaunchBinding | BaseWorkerLaunch = BaseWorkerLaunch.CURRENT,
                    configuration: models_registry.LaunchModelConfiguration | None = None,
                    ) -> WorkerStart:
    if isinstance(role, WorkerRoleUnavailable):
        return StartRefused(StartRefusal.ROLE_UNAVAILABLE, role.reason)
    if role not in staff.WORKER_ROLES:
        return StartRefused(StartRefusal.UNKNOWN_ROLE, str(role))
    record = staff.snapshot()
    owner = record.by_id(parent)
    if owner is None or base_kind(owner.kind) not in ("unit", "showrunner"):
        return AdmissionRefused("only a unit or showrunner can admit a worker")
    try:
        paths = enrolled_worker_owner(owner)
        if isinstance(paths, EnrolledPaths) and (refusal := review_role_refusal(owner, role)):
            return refusal
    except (OSError, ValueError, ProductionPathsError, staff.StaffRefused, staff.StaffUnreadable) as error:
        return AdmissionRefused(str(error))
    expected = worker_admission.find_worker(record, parent, name.value)
    keep_model = isinstance(policy, UseRolePolicy)
    try:
        with ExitStack() as operations, ExitStack() as recorder_lock:
            held = operations.enter_context(worker_lock(parent, name, blocking=expected is None)) if isinstance(lock, WorkerLockAtUse) else lock
            if isinstance(held, Kept):
                return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, held.blocker)
            record = staff.snapshot()
            existing = worker_admission.find_worker(record, parent, name.value)
            if (existing is not None and is_test_kind(existing.kind)
                    and isinstance(existing.job_binding, staff.DocumentJobBinding)):
                return AdmissionRefused("A document job cannot resume as an ordinary worker.\n" +
                                        "An ordinary launch does not apply the saved document access rules.")
            if (isinstance(design_claim, staff.DesignWorkerClaim) and existing is not None
                    and existing.design_claim != design_claim):
                return AdmissionRefused("the worker belongs to another role")
            if (not held.active or held.parent != parent or held.name != name
                    or (existing is None and held.bound)
                    or (existing is not None and not held.owns(existing))
                    or (expected is not None and (existing is None or existing.id != expected.id
                                                  or existing.current_session != expected.current_session))):
                return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, "worker lock does not own this worker")
            # An account move supplies the settings of the conversation it resumes.
            if isinstance(policy, LaunchPolicy) and isinstance(policy.configuration, models_registry.LaunchModelConfiguration):
                configuration = configuration or policy.configuration
            if (binding is BaseWorkerLaunch.CURRENT and not role.startswith("astra-")
                    and (isinstance(policy, UseRolePolicy) or configuration is not None)
                    and not (isinstance(account, DestinationWorkerAccount) and isinstance(policy, LaunchPolicy))):
                try:
                    configuration = configuration or models_registry.launch_snapshot()
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    context = role if isinstance(policy, UseRolePolicy) else name.value
                    return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, f"{context}: {error}")
                if models_registry.roles_configured(configuration):
                    selected_launch = bind_worker_launch(record, owner, name, role, policy, configuration=configuration)
                    if isinstance(selected_launch, StartRefused):
                        return selected_launch
                    binding = selected_launch
            if isinstance(binding, WorkerLaunchBinding):
                if (binding.parent, binding.name, binding.role) != (parent, name, role) or not binding.matches(existing):
                    return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, "the selected worker changed before startup")
                if paused := binding.hold():
                    return AdmissionRefused(paused.refusal())
                policy = binding.policy
            elif isinstance(policy, UseRolePolicy):
                checked = checked_worker_policy(role, existing, configuration=configuration)
                if isinstance(checked, StartRefused):
                    return checked
                policy = checked.launch
            if isinstance(dispatch_run, HolderRun):
                run = worker_run(existing if existing is not None else owner, record=record, scanned=runs)
                if existing is not None and not isinstance(worker_dispatch_state(existing, run, held), DispatchHoldsWorker):
                    run = worker_run(owner, record=record, scanned=runs)
            else:
                run = dispatch_run.directory.absolute()
            if isinstance(paths, EnrolledPaths):
                if refusal := review_run_refusal(owner, run, paths):
                    return refusal
                if policy.sandbox != READ_ONLY_SANDBOX or policy.permission != "plan":
                    return AdmissionRefused("showrunner review requires a read-only launch policy")
                policy = replace(policy, tools=ToolAccess.SHOWRUNNER_REVIEW)
            fields = unit_runs.read_run_fields(run) if isinstance(dispatch_run, HolderRun) else None
            if fields is not None and unit_runs.terminal_run(fields):
                return AdmissionRefused(f"{run}: the run has ended dispatch admission")
            allowed = worker_admission.WorkerStartAllowed(name.value, parent, run,
                worker_admission.ExistingWorkerSlot(existing) if existing is not None else worker_admission.NewWorkerSlot(),
                design_claim)
            target = SelectedWorkers(frozenset({name.value})) if selection == "by_name" else selection
            with worker_admission.worker_operation(allowed):
                if fields is None:
                    checked_fields = dispatch_run_fields(parent, run, record=staff.snapshot())
                    if isinstance(checked_fields, AdmissionRefused):
                        return checked_fields
                    if unit_runs.terminal_run(checked_fields):
                        return AdmissionRefused(f"{run}: the run has ended dispatch admission")
                    locked_fields = _lock_dispatch_run(owner, run, paths, recorder_lock)
                    if isinstance(locked_fields, AdmissionRefused):
                        return locked_fields
                    fields = locked_fields
                phase = _worker_phase(fields, owner, existing, run, record) if phase is None else phase
                berth_session = phase_reservation.phase_session_for_owner(owner, run, phase) if phase else ""
                result = _start_locked(owner, name, role, policy, account, allowed, held, codex, paths,
                                       keep_model=keep_model, selection=target, dispatch_run=dispatch_run,
                                       recorder_lock=recorder_lock, berth_session=berth_session, binding=binding)
                if isinstance(result, OpenWorker) and result.row.role != staff.KnownWorkerRole(role):
                    return replace(result, row=staff.set_worker_role(result.row.id, staff.KnownWorkerRole(role)))
                return result
    except (worker_admission.AdmissionRefused, staff.StaffRefused) as error:
        return AdmissionRefused(str(error))


def first_turn_session(client: herdr.Herdr, pane: str, terminal: str) -> str:
    """Send the first prompt and wait for the first Codex turn to end."""
    settings = conf.read("direct")
    deadline = time.monotonic() + settings.number("worker_first_turn_seconds")
    with operation_deadline.within(deadline):
        client.prompt_terminal(pane, terminal, settings.text("worker_first_turn_text"))
        return wait_first_turn(client, pane, deadline)


def wait_first_turn(client: herdr.Herdr, pane: str, deadline: float, *, session: str = "") -> str:
    """Read the session report and wait for the first Codex turn to end."""
    failure = "first turn timed out"
    while time.monotonic() < deadline:
        try:
            with operation_deadline.within(deadline):
                session = session or client.native_session(pane, "codex", operation_deadline.remaining(herdr.PROGRAM_TIMEOUT_SECONDS))
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            failure = str(error)
            _ = Event().wait(max(0, min(herdr.PANE_POLL_SECONDS, deadline - time.monotonic())))
            continue
        remaining_ms = int(max(0, deadline - time.monotonic()) * 1000)
        with operation_deadline.within(deadline):
            if remaining_ms <= 0 or isinstance(client.wait_turn_end(pane, remaining_ms), herdr.WaitTimedOut):
                raise herdr_types.HerdrFailure("first turn timed out")
        return session
    raise herdr_types.HerdrFailure(failure)


def _codex_start_session(client: herdr.Herdr, pane: str, *,
                         pane_row: Mapping[str, object] | herdr.PaneNotRead = herdr.PANE_NOT_READ) -> str:
    row = client.pane_row(pane) if isinstance(pane_row, herdr.PaneNotRead) else pane_row
    if isinstance(row, herdr.NoPane):
        raise herdr_types.HerdrFailure("Codex pane is missing")
    if row.get("session_id"):
        return client.native_session(pane, "codex", herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=row)
    return first_turn_session(client, pane, str(row.get("terminal_id", "")))



def unpublished_cleanup_text(result: UnpublishedWorker) -> str:
    return result.cleanup.value.format(pane=result.pane)


def _uses_dispatch_run(process: herdr.NativeAgentProcess, run: Path) -> bool:
    directory = process.environment.get("UNIT_RUN_DIR") or process.environment.get("PLAN_DELEGATE_BOARD_DIR")
    return bool(directory and Path(directory).is_absolute() and Path(directory).resolve() == run.resolve())


def _start_locked(owner: staff.StaffRow, name: WorkerName, role: WorkerRole, policy: LaunchPolicy,
                  account: ConfiguredWorkerAccount | DestinationWorkerAccount | accounts.AccountSelection,
                  allowed: worker_admission.WorkerStartAllowed, lock: WorkerLockHold,
                  codex: herdr.CodexConversations | herdr.CodexLaunchRead,
                  paths: EnrolledPaths | OrdinaryWorkerOwner, *, keep_model: bool,
                  selection: SelectedWorkers | SelectedWorkerRows,
                  dispatch_run: DispatchRun | HolderRun,
                  recorder_lock: ExitStack, berth_session: str,
                  binding: WorkerLaunchBinding | BaseWorkerLaunch = BaseWorkerLaunch.CURRENT) -> WorkerStart:
    from scripts.accounts import accounts

    started = time.monotonic()
    try:
        settings = conf.read("direct")
        start_seconds = settings.number("pane_agent_start_seconds")
        publish_lock_seconds = settings.number("worker_publish_lock_seconds")
    except conf.Unusable as error:
        return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, str(error))
    deadline = started + start_seconds
    client = _client()
    record = staff.snapshot()
    refreshed = worker_admission.find_worker(record, owner.id, name.value)
    if isinstance(allowed.slot, worker_admission.ExistingWorkerSlot):
        expected = allowed.slot.row
        if (refreshed is None or refreshed.id != expected.id or not lock.owns(refreshed)
                or refreshed.current_session != expected.current_session):
            return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, "the worker changed before startup")
    elif refreshed is not None:
        return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, "the worker changed before startup")
    kind = (refreshed.kind if refreshed is not None
            else staff.admission_kind("worker", allowed.name, parent_kind=owner.kind))
    if kind not in ("worker", "test_worker"):
        return AdmissionRefused("the admitted row is not a worker")
    if isinstance(binding, WorkerLaunchBinding):
        if paused := binding.hold():
            return AdmissionRefused(paused.refusal())

    def read_evidence(membership: staff.StaffSnapshot) -> PaneEvidence:
        herdr.refresh_restore_pane_evidence()
        return _evidence(owner.id, membership, client, selection=selection)

    evidence = read_evidence(record)
    current = next((state for state in evidence.states if state.row.name == name.value), None)
    row = current.row if current is not None else None
    claim = row.design_claim if row is not None and isinstance(row.design_claim, staff.DesignWorkerClaim) else allowed.design_claim
    if isinstance(claim, staff.DesignWorkerClaim):
        from scripts.astra.design_roles import PRIVATE_DESIGN_ROOT_ENV

        if not os.environ.get(PRIVATE_DESIGN_ROOT_ENV):
            claim = staff.NO_DESIGN_WORKER_CLAIM
    if isinstance(claim, staff.DesignWorkerClaim) and role != f"astra-{claim.role}":
        return AdmissionRefused("the worker role differs from its design claim")
    backend = staff.backend(row) if row is not None else staff.BACKEND_UNAVAILABLE
    switching = not isinstance(backend, staff.BackendUnavailable) and backend.family != policy.settings.kind
    restored_switch = RestoredPassClose(allowed.run, role) if switching else None
    explicit = isinstance(dispatch_run, DispatchRun)
    recheck_run_before_restart = False
    if row is not None and not lock.owns(row):
        return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, "the worker changed before startup")
    if isinstance(current, (ProcessUnknownWorker, UncertainWorker)):
        return current
    if isinstance(paths, EnrolledPaths):
        try:
            if isinstance(current, OpenWorker):
                require_review_process(client, current.pane, paths)
            elif row is not None and isinstance(backend, staff.CodexBackend):
                retained = pane_record.publication_for_session(row.current_session, record=record)
                if retained is not None and not _codex_read_only(retained.entry.get("codex_policy", [])):
                    return AdmissionRefused("the retained Codex worker launch does not prove read-only access")
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
            return AdmissionRefused(str(error))
    if current is None:
        pane = _interrupted_pane(owner, name.value, evidence, client)
        if isinstance(pane, (StartRefused, UncertainWorker, ProcessUnknownWorker)):
            return pane
        if isinstance(pane, herdr.NoPane) and isinstance(claim, staff.DesignWorkerClaim):
            from scripts.astra import design_roles

            if design_roles.private_start_needs_recovery_pane(claim):
                return AdmissionRefused("the interrupted design launch has no proved recovery pane")
        if not isinstance(pane, herdr.NoPane):
            pane = dict(pane)
            identity = _text(pane, "pane_id")
            unknown = next((item for item in evidence.scan.unknown if item.pane == identity), None)
            try:
                activity = client.pane_activity(identity)
                if unknown is not None:
                    info = herdr.json_object(client.result("pane", "process-info", "--pane", identity).get("process_info"),
                                             "recovery process info")
                    if not (policy.settings.kind == "codex" and herdr.codex_without_session(info)):
                        return ProcessUnknownWorker(owner, identity, _text(pane, "terminal_id"), _worker_reuse_reason(unknown))
            except (worker_admission.AdmissionRefused, herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                return ProcessUnknownWorker(owner, identity, _text(pane, "terminal_id"), str(error))
            if not isinstance(activity, herdr.PaneAtShell):
                if isinstance(claim, staff.DesignWorkerClaim):
                    return _uncertain(owner, "the interrupted design worker lacks published policy proof")
                test_worker = kind == "test_worker"
                if explicit or test_worker:
                    try:
                        family = policy.settings.kind
                        target = (moves.test_member_account("workers" if family == "codex" else "showrunners")
                                  if test_worker else None)
                        running = client.native_pane_process(identity, policy.settings.kind,
                            herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=pane)
                        if target is not None:
                            variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
                            home = Path(running.environment.get(variable) or Path.home() / f".{family}")
                            label = accounts.codex_home_label(home) if family == "codex" else accounts.claude_config_label(home)
                            if family == "claude" and home.resolve() != accounts.claude_account_dir(target.label).resolve():
                                return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE,
                                    f"{home}: the Claude test account {target.label} uses another home")
                            if family == "codex" and note_file.canonical_label(label) != target.label:
                                return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE,
                                    f"{label}: the {family} test account is {target.label}")
                        if explicit and not _uses_dispatch_run(running, allowed.run):
                            return StartRefused(StartRefusal.PANE_NOT_AT_SHELL, "interrupted worker uses another run")
                    except role_map.RoleAccountUnavailable as error:
                        return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE, str(error))
                    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                        return _uncertain(owner, f"running launch environment is unproved: {error}")
                if isinstance(paths, EnrolledPaths):
                    try:
                        require_review_process(client, identity, paths)
                    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                        return AdmissionRefused(str(error))
                recorder_lock.close()
                try:
                    native = (_codex_start_session(client, identity, pane_row=pane) if policy.settings.kind == "codex" else
                              client.native_session(identity, policy.settings.kind, herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=pane))
                    if policy.settings.kind == "codex":
                        entry = client.codex_launch(identity)
                        entry["name"] = name.value
                        pane_launch.write(pane_launch.record_directory() / f"{client.session}.json", entry)
                        row = worker_admission.publish(allowed, native,
                            launch_home=pane_launch.config_home(entry, record=record)).row
                        lock.bind(row, deadline=time.monotonic() + publish_lock_seconds)
                        pane_launch.write(pane_launch.record_directory() / f"{client.session}.json", entry)
                    else:
                        row = worker_admission.publish(allowed, native).row
                        lock.bind(row, deadline=time.monotonic() + publish_lock_seconds)
                except (worker_admission.AdmissionRefused, herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                    if row is not None:
                        return _uncertain(row, f"launch proof is incomplete: {error}")
                    return UnpublishedWorker(identity, str(error))
                record = staff.snapshot()
                recovered = read_evidence(record)
                state = next((item for item in recovered.states if item.row.id == row.id), None)
                if isinstance(state, OpenWorker) and berth_session:
                    current, evidence = state, recovered
                    recheck_run_before_restart = explicit
                elif isinstance(state, (OpenWorker, ProcessUnknownWorker, UncertainWorker)):
                    _layout_after_open(owner.id, recovered, publish_lock_seconds)
                    return state
                else:
                    return _uncertain(row, "retained launch proof is incomplete")
    try:
        configuration = (models_registry.current_launch_snapshot()
                         if isinstance(account, DestinationWorkerAccount) and not keep_model
                         else models_registry.FRESH_LAUNCH_CONFIGURATION)
        if isinstance(binding, WorkerLaunchBinding):
            configured = binding.configured
        elif row is None and kind == "test_worker":
            configured = _configured_worker_profile(row, policy.settings, test_role=True)
        elif row is not None and row.role == staff.KnownWorkerRole(role):
            configured = member_launch.configured_launch(row.id, worker_family=policy.settings.kind, configuration=configuration)
        else:
            configured = member_launch.worker_launch(role, policy.settings.kind,
                member=row if row is not None else member_launch.LAUNCH_WITHOUT_STAFF, kind=kind, configuration=configuration)
        if configured.account.tool != policy.settings.kind:
            return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, "the worker launch family changed")
        if isinstance(account, DestinationWorkerAccount):
            if note_file.canonical_label(account.label) != configured.account.label:
                return StartRefused(StartRefusal.ACCOUNT_UNAVAILABLE,
                    f"{account.label} is not the configured worker account {configured.account.label}")
            selected = account
            if isinstance(configuration, models_registry.LaunchModelConfiguration) and models_registry.roles_configured(configuration):
                configured = replace(configured, model=member_launch.ModelId(policy.settings.model),
                                     effort=member_launch.Effort(policy.settings.effort))
        else:
            selected = accounts.configured_launch_account(configured)
    except (OSError, ValueError) as error:
        return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, str(error))
    if (policy.settings.model, policy.settings.effort) != (configured.model, configured.effort):
        print(f"{name.value}: configured {configured.account.label}, {configured.model}, {configured.effort}. "
              + "Use /set_model, then restart to change the model or effort.", file=sys.stderr)
    environment = launch_environment(policy, selected, row is not None and not switching)
    if isinstance(environment, StartRefused):
        return environment
    if isinstance(paths, EnrolledPaths):
        directory = paths.main
    elif claimed := os.environ.get(CLAIMED_WORKING_DIR_ENV):
        directory = Path(claimed).resolve()
    else:
        directory = owner.worktree.path if isinstance(owner.worktree, staff.PresentWorktree) else Path.cwd()
    role_environment: dict[str, str] = {}
    if isinstance(claim, staff.DesignWorkerClaim):
        try:
            role_environment = _private_design_identity(claim)
        except (OSError, ValueError) as error:
            return AdmissionRefused(f"{name.value}: native role policy is unproved. {error}")
        policy = replace(policy, tools=ToolAccess.BOUND_DESIGN if claim.role == "designer" else ToolAccess.DOCUMENT_REVIEW)
    if isinstance(current, OpenWorker):
        passed = worker_pass(current.row, allowed.run)
        dispatch = worker_dispatch_state(current.row, worker_run(current.row, record=record), lock)
        if passed.get("kind") != role and isinstance(dispatch, DispatchHoldsWorker):
            return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, dispatch.blocker)
        changing_run = False
        if not switching:
            matches = _live_policy(current, policy, client, same_role=keep_model and passed.get("kind") == role)
            if isinstance(matches, UncertainWorker):
                return matches
            same_run = True
            same_account = True
            same_berth = True
            same_design = not role_environment
            check_run = base_kind(owner.kind) == "unit" and not passed
            if isinstance(matches, RetainedWorkerToolPolicy):
                try:
                    pane_row = next(pane for pane in evidence.panes if pane.get("pane_id") == current.pane)
                    launched = client.native_pane_process(current.pane, policy.settings.kind, herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=pane_row)
                except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                    if explicit or berth_session or passed.get("status") != "active":
                        return _uncertain(current.row, f"running launch environment is unproved: {error}")
                else:
                    same_berth = launched.environment.get(phase_reservation.SESSION_ENVIRONMENT, "") == berth_session
                    if explicit:
                        same_run = _uses_dispatch_run(launched, allowed.run)
                    elif check_run:
                        same_run = launched.environment.get("UNIT_RUN_DIR") == str(allowed.run)
                    key = "CODEX_HOME" if policy.settings.kind == "codex" else "CLAUDE_CONFIG_DIR"
                    default_home = str(Path.home() / ".codex" if policy.settings.kind == "codex" else accounts.main_config_dir())
                    running_home = Path(launched.environment.get(key, default_home)).expanduser().resolve()
                    selected_home = Path(environment[key]).expanduser().resolve()
                    same_account = running_home == selected_home
                    generation = launched.environment.get(DESIGN_GENERATION_ENV, "")
                    if role_environment and same_account and os.environ.get(DESIGN_GENERATION_ENV, generation) == generation:
                        try:
                            if not generation.isdecimal():
                                raise ValueError("the running launch has no binding generation")
                            _ = _design_launch_capabilities(policy, dict(launched.environment), directory,
                                                            {**role_environment, DESIGN_GENERATION_ENV: generation},
                                                            matches.arguments)
                        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
                            return AdmissionRefused(f"{name.value}: native role policy is unproved. {error}")
                        same_design = True
            if matches and same_run and same_account and same_berth and same_design:
                recorder_lock.close()
                _layout_after_open(owner.id, evidence, publish_lock_seconds)
                return current
            changing_run = explicit and not same_run
        if explicit and not current.status.idle:
            return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, f"agent state is {current.status.value}")
        proof = LegacyPassCloseProof.RESTART_REPLY if changing_run else LegacyPassCloseProof.DISPATCH_DONE
        closable = can_close(current, lock=lock, legacy_proof=proof, restored_switch=restored_switch)
        if isinstance(closable, Kept):
            return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, closable.blocker)
        if recheck_run_before_restart:
            fields = _lock_dispatch_run(owner, allowed.run, paths, recorder_lock)
            if isinstance(fields, AdmissionRefused):
                return fields
    elif switching and current is not None:
        closable = can_close(current, lock=lock, restored_switch=restored_switch)
        if isinstance(closable, Kept):
            return StartRefused(StartRefusal.BUSY_ROLE_CHANGE, closable.blocker)
    if isinstance(policy.configuration, models_registry.LaunchModelConfiguration):
        environment = policy.configuration.environment(environment)
    launch_home = (staff.SessionHome(Path(environment["CODEX_HOME"]))
                   if policy.settings.kind == "codex" else staff.HomeUnknown())
    environment["UNIT_TEAM_ROLE"] = name.value
    unset_environment = frozenset({"STAFF_ID"})
    if isinstance(claim, staff.DesignWorkerClaim):
        try:
            role_environment[DESIGN_GENERATION_ENV] = _private_design_generation(claim)
        except (OSError, ValueError) as error:
            return AdmissionRefused(f"{name.value}: native role policy is unproved. {error}")
    environment.update(role_environment)
    if berth_session:
        environment[phase_reservation.SESSION_ENVIRONMENT] = berth_session
        if (is_test_kind(kind)
                and phase_reservation.retained_phase_environment(owner).get("UNIT_RUN_DIR") == str(allowed.run)):
            environment[BOUND_PHASE_ENVIRONMENT] = "1"
    else:
        unset_environment |= {phase_reservation.SESSION_ENVIRONMENT}
    if explicit or base_kind(owner.kind) == "unit" or isinstance(paths, EnrolledPaths):
        environment["UNIT_RUN_DIR"] = str(allowed.run)
    if temporary := os.environ.get("TMPDIR"):
        environment["TMPDIR"] = temporary
    prepared = herdr.prepare_session_environment(str(row.current_session) if row is not None and not switching else "", str(directory), environment,
                                               unset_environment)
    if isinstance(prepared, nix_env.Refused):
        return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, str(prepared))
    capabilities: DesignLaunchCapabilities | None = None
    if role_environment:
        identity = str(row.current_session) if row is not None and not switching else ""
        launch_policy = replace(policy, settings=policy.settings._replace(model=configured.model, effort=configured.effort))
        try:
            private_environment = _private_client_environment(prepared, configured)
            capabilities = _design_launch_capabilities(launch_policy, private_environment, prepared.directory,
                                                       role_environment, launch_arguments(launch_policy, identity, directory))
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            return AdmissionRefused(f"{name.value}: native role policy is unproved. {error}")
        prepared = replace(prepared, env=dict(capabilities.environment))
    if isinstance(current, OpenWorker) and not switching:
        herdr.forget_pane_evidence(client.session, current.pane)
        if not _stop_row(current.row, client, deadline=deadline):
            return _uncertain(current.row, "agent stop is incomplete; pane retained")
        current = StoppedWorker(current.row, current.pane, current.terminal)
    destination: herdr.SplitPane | herdr.ExistingPane | DestinationAfterSourceRelease
    if switching:
        destination = DestinationAfterSourceRelease()
    elif isinstance(current, StoppedWorker):
        _retire_launch(current.row, client, record)
        destination = herdr.ExistingPane(current.pane, current.terminal)
    else:
        try:
            available = _destination(owner, name.value, evidence, client)
        except conf.Unusable as error:
            return StartRefused(StartRefusal.INVALID_ROLE_CONFIGURATION, str(error))
        if isinstance(available, (StartRefused, UncertainWorker, ProcessUnknownWorker)):
            return available
        destination = available
    if isinstance(destination, herdr.ExistingPane):
        panes = client.panes()
        if sum(pane.get("terminal_id") == destination.terminal for pane in panes) != 1:
            return _uncertain(row or owner, "terminal moved or duplicated before start")
        if not any(pane["pane_id"] == destination.pane and pane.get("terminal_id") == destination.terminal for pane in panes):
            return _uncertain(row or owner, "terminal moved before start")
        if not isinstance(current, StoppedWorker) and not isinstance(client.pane_activity(destination.pane), herdr.PaneAtShell):
            return StartRefused(StartRefusal.PANE_NOT_AT_SHELL, "recovery pane has foreground work")
    launches: list[herdr.AgentLaunched] = []
    launch_terminals: dict[str, str] = {}
    launch_processes: dict[str, herdr.AgentProcessIdentity] = {}
    launch_destinations: dict[str, herdr.SplitPane | herdr.ExistingPane] = {}
    first_turn_launches: dict[str, pane_launch.PaneLaunch] = {}

    def start(handoff: worker_admission.FamilyHandoff) -> str:
        launch_destination = destination
        launch_evidence = evidence
        if isinstance(launch_destination, DestinationAfterSourceRelease):
            if isinstance(current, (OpenWorker, StoppedWorker)):
                if not client.close_tab_confirmed(current.pane, target=str(current.row.current_session), terminal=current.terminal):
                    raise herdr_types.HerdrFailure("source pane close is incomplete")
                _retire_launch(current.row, client, record)
            fresh = read_evidence(record)
            selected = _destination(owner, name.value, fresh, client)
            if isinstance(selected, StartRefused):
                raise worker_admission.AdmissionRefused(selected.detail)
            if isinstance(selected, (UncertainWorker, ProcessUnknownWorker)):
                raise worker_admission.AdmissionRefused(selected.reason)
            launch_destination = selected
            launch_evidence = fresh
        launch = partial(herdr.launch_prepared_agent, codex=codex) if isinstance(codex, herdr.CodexConversations) else herdr.launch_prepared_agent
        identity = str(row.current_session) if row is not None and not switching else ""
        launch_policy = replace(policy, settings=policy.settings._replace(model=configured.model, effort=configured.effort))
        arguments = launch_arguments(launch_policy, identity, directory) if capabilities is None else list(capabilities.arguments)
        opening = (herdr.OpeningPrompt(handoff.opening()) if isinstance(handoff, worker_admission.CatchUpHandoff)
                   else herdr.NoOpeningPrompt())

        def launch_at(selected: herdr.SplitPane | herdr.ExistingPane) -> herdr.AgentLaunched:
            return launch(client.session, selected, prepared, policy.settings.kind,
                arguments, opening,
                int(start_seconds * 1000), agent=name.value, agent_name=agent_name(owner, name.value),
                configured=configured)

        with recorder_lock.pop_all():
            if role_environment and row is None and isinstance(claim, staff.DesignWorkerClaim):
                from scripts.astra import design_roles

                design_roles.mark_private_role_start(claim)
            try:
                launched = launch_at(launch_destination)
            except herdr_types.HerdrFailure as error:
                parents = launch_evidence.scan.found.get(owner.id, [])
                if (error.code != "pane_not_found" or not isinstance(launch_destination, herdr.SplitPane)
                        or len(parents) != 1 or launch_destination.of_pane == _text(parents[0], "pane_id")):
                    raise
                launch_destination = _parent_split(_text(parents[0], "pane_id"), launch_destination.ratio,
                                                   launch_destination.label)
                launched = launch_at(launch_destination)
        launches.append(launched)
        launch_destinations[launched.pane] = launch_destination
        pane = client.pane_row(launched.pane)
        if isinstance(pane, herdr.NoPane) or not (terminal := pane.get("terminal_id", "")):
            raise herdr_types.HerdrFailure("launched terminal is missing")
        if isinstance(launch_destination, herdr.ExistingPane) and terminal != launch_destination.terminal:
            raise herdr_types.HerdrFailure("launched terminal changed")
        launch_terminals[launched.pane] = terminal
        process = client.pane_agent_process(launched.pane, terminal)
        if isinstance(process.start_ticks, herdr.ProcessGenerationUnavailable):
            raise herdr_types.HerdrFailure(process.start_ticks.reason)
        launch_processes[launched.pane] = process
        if isinstance(paths, EnrolledPaths):
            require_review_process(client, launched.pane, paths)
        outcome = launched.outcome
        # A fresh session can lack the transcript identity needed to send the opening.
        deferred_opening = (opening if isinstance(opening, herdr.OpeningPrompt)
                            and type(outcome) is herdr.PromptNotSubmitted and outcome.state == "not_sent" else None)
        if not identity and policy.settings.kind == "codex":
            if isinstance(outcome, herdr.PromptNotSubmitted) and deferred_opening is None:
                raise herdr_types.HerdrFailure(outcome.reason)
            native = _codex_start_session(client, launched.pane)
            command = member_launch.codex_command(arguments, environment=prepared.env)
            entry = pane_launch.launch(launched.pane, native, str(prepared.directory),
                command.environment, command.argv, kind="codex")
            entry["name"] = name.value
            pane_launch.write(pane_launch.record_directory() / f"{client.session}.json", entry)
            first_turn_launches[launched.pane] = entry
        else:
            native = client.native_session(launched.pane, policy.settings.kind, herdr.PROGRAM_TIMEOUT_SECONDS)
        if deferred_opening is not None:
            client.prompt(launched.pane, deferred_opening.text, target=native,
                          proof=herdr.SubmitStarts(int(start_seconds * 1000)))
            launches[-1] = replace(launched, outcome=herdr.PromptSubmitted(datetime.now(timezone.utc)))
        return native

    def created_pane() -> CreatedWorkerPane | NoCreatedWorkerPane:
        launched = launches[-1]
        if isinstance(launch_destinations[launched.pane], herdr.ExistingPane):
            return NO_CREATED_WORKER_PANE
        return CreatedWorkerPane(launch_terminals.get(launched.pane, ""))

    def cleanup(identity: str) -> worker_admission.CleanupOutcome:
        if not launches:
            return worker_admission.NoDestinationToStop()
        pane = launches[-1].pane
        with redirect_stderr(io.StringIO()) as errors:
            try:
                terminal = launch_terminals.get(pane, "")
                observed = client.pane_row(pane)
                if not terminal or isinstance(observed, herdr.NoPane) or not observed.get("terminal_id"):
                    raise herdr_types.HerdrFailure("launched terminal is missing")
                if observed.get("terminal_id") != terminal:
                    raise herdr_types.HerdrFailure("launched terminal changed")
                process = launch_processes.get(pane)
                if process is None:
                    raise herdr_types.HerdrFailure("launched process identity is unavailable")
                proved = identity
                if switching or isinstance(launch_destinations[pane], herdr.ExistingPane):
                    proved = client.native_session(pane, policy.settings.kind, herdr.PROGRAM_TIMEOUT_SECONDS, pane_row=observed)
                if client.pane_agent_process(pane, terminal) != process:
                    raise herdr_types.HerdrFailure("launched agent process changed")
                if switching or isinstance(launch_destinations[pane], herdr.ExistingPane):
                    if identity and proved != identity:
                        raise herdr_types.HerdrFailure("launched agent identity changed")
                    client.quit_agent(pane, terminal, proved, start_seconds)
                    if switching and not isinstance(launch_destinations[pane], herdr.ExistingPane):
                        if not client.close_terminal_pane(pane, terminal):
                            raise herdr_types.HerdrFailure("pane close was not confirmed")
                else:
                    close_pane = cast(Callable[..., bool], client.close_pane)
                    if not close_pane(pane, target=process):
                        raise herdr_types.HerdrFailure("pane close was not confirmed")
            except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                detail = " ".join((errors.getvalue() or str(error)).split())
                result = worker_admission.DestinationRetained(pane, detail)
            else:
                return worker_admission.DestinationStopped()
        print(f"anomaly: {pane}: cleanup failed: {result.reason}", file=sys.stderr)
        return result

    identity = ""
    switched = False
    try:
        if switching:
            request = hashlib.sha256(f"{row.current_session if row else ''}:{policy.settings.kind}".encode()).hexdigest()
            published = worker_admission.switch_worker(allowed, policy.settings.kind, start=start,
                dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION, cleanup=cleanup, request=request,
                launch_home=launch_home)
            row = published.row
            switched = True
        else:
            identity = start(worker_admission.NoFamilyHandoff())
            if row is not None and identity != row.current_session:
                return _uncertain(row, "launch proves another native session; pane retained")
            if row is None:
                row = worker_admission.publish(allowed, identity, launch_home=launch_home).row
                lock.bind(row, deadline=time.monotonic() + publish_lock_seconds)
        launched = launches[-1]
        if launched.pane in first_turn_launches:
            pane_launch.write(pane_launch.record_directory() / f"{client.session}.json", first_turn_launches[launched.pane])
    except (worker_admission.AdmissionRefused, herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        if not launches:
            return _uncertain(row or owner, f"agent launch is incomplete; pane retained: {error}")
        if row is not None:
            if (not switching or switched) and not isinstance(launch_destinations[launches[-1].pane], herdr.ExistingPane):
                _ = cleanup(identity)
            return _uncertain(row, f"launch proof is incomplete: {error}")
        launched = launches[-1]
        admitted = staff.initial_snapshot().by_current_session(identity) if identity else None
        if admitted is not None:
            return IncompleteStart(admitted, launched.pane, str(error), created_pane())
        outcome = cleanup(identity)
        existing_pane = isinstance(launch_destinations.get(launched.pane), herdr.ExistingPane)
        stopped = isinstance(outcome, worker_admission.DestinationStopped)
        status = ((UnpublishedCleanup.AGENT_STOPPED if stopped else UnpublishedCleanup.AGENT_STOP_FAILED)
                  if existing_pane else (UnpublishedCleanup.PANE_CLOSED if stopped else UnpublishedCleanup.PANE_CLOSE_FAILED))
        return UnpublishedWorker(launched.pane, str(error), status)
    launched = launches[-1]
    if isinstance(launched.outcome, herdr.PromptNotSubmitted):
        return IncompleteStart(row, launched.pane, launched.outcome.reason, created_pane())
    herdr.forget_pane_evidence(client.session, launched.pane)
    fresh = read_evidence(staff.snapshot())
    result = next((state for state in fresh.states if state.row.id == row.id), None)
    _layout_after_open(owner.id, fresh, publish_lock_seconds)
    if isinstance(result, (OpenWorker, ProcessUnknownWorker)):
        return replace(result, created_pane=created_pane())
    if isinstance(result, UncertainWorker):
        return result
    state_kind = type(result).__name__ if result is not None else "missing"
    scan_reason = next((item.reason for item in fresh.scan.unknown if item.pane == launched.pane), "none")
    tab = next((_text(pane, "tab_id") for pane in fresh.panes if _text(pane, "pane_id") == launched.pane), "")
    parent_tab = "yes" if tab and tab in fresh.parent_tabs else "no"
    return _uncertain(row,
        f"agent launch is incomplete; state={state_kind}; scan={scan_reason}; parent_tab={parent_tab}")


def _retire_launch(row: staff.StaffRow, client: herdr.Herdr, record: staff.StaffSnapshot) -> None:
    path = pane_launch.record_directory() / f"{client.session}.json"
    for pane, entry in pane_launch.read_valid_entries(path).items():
        owner = record.by_member_reference(pane_launch.reference_id(entry))
        if owner is not None and owner.id == row.id and pane_launch.agent_kind(entry) == "codex":
            pane_launch.retire_launch(path, pane, entry)


@dataclass(frozen=True)
class _ParkedTerminalLaunch(progress_history.ParkedWorkerLaunch):
    terminal_id: str


def _parked_launch(worker: OpenWorker, client: herdr.Herdr) -> _ParkedTerminalLaunch:
    herdr.forget_pane_evidence(client.session, worker.pane)
    info = herdr.json_object(client.result("pane", "process-info", "--pane", worker.pane).get("process_info"),
                             "worker launch policy")
    owner = herdr.foreground_pane_owner(info)
    pane = client.pane_row(worker.pane)
    if (not isinstance(owner, (herdr.ProvedCodexForeground, herdr.ProvedClaudeForeground))
            or isinstance(pane, herdr.NoPane) or pane.get("terminal_id") != worker.terminal
            or herdr.read_foreground_pane_owner(owner, pane).current_identity != worker.row.current_session):
        raise ValueError("the worker launch does not match the pane")
    settings = kept_settings(models_registry.LaunchSettings(owner.kind, "", "", ""), owner.arguments)
    pairs = dict(zip(owner.arguments, owner.arguments[1:]))
    sandbox, permission = pairs.get("--sandbox", ""), pairs.get("--permission-mode", "")
    if (not settings.model or owner.kind == "codex" and
            (not sandbox or pairs.get("--ask-for-approval") != "never") or owner.kind == "claude" and not permission):
        raise ValueError("the worker launch settings are incomplete")
    return _ParkedTerminalLaunch(str(worker.row.current_session), owner.kind, settings.model,
        settings.effort, settings.service_tier, sandbox, permission, worker.terminal)


@herdr.pane_evidence_run()
def close(parent: StaffId, name: WorkerName, *,
          lock: WorkerLockHold | WorkerLockAtUse = WorkerLockAtUse.ACQUIRE,
          park: ParkWaitingPass | CloseEndedPane = CloseEndedPane.CHECK) -> Closed | Kept | UncertainWorker:
    with ExitStack() as operations:
        held = operations.enter_context(worker_lock(parent, name, blocking=True)) if isinstance(lock, WorkerLockAtUse) else lock
        if isinstance(held, Kept):
            return held
        client = _client()
        record = staff.snapshot()
        row = worker_admission.find_worker(record, parent, name.value)
        if (not held.active or held.parent != parent or held.name != name
                or (row is None and held.bound) or (row is not None and not held.owns(row))):
            return Kept("the worker changed before close")
        if row is None:
            _layout(parent, _evidence(parent, record, client))
            return Closed()
        with staff.row_operation(str(row.id)):
            read = _read_panes(record, client)
            if isinstance(read, PaneReadUnavailable):
                return _uncertain(row, read.reason)
            evidence = _parent_evidence(parent, record, read, client,
                                        selection=SelectedWorkers(frozenset({name.value})))
            observed = next((item for item in evidence.states if item.row.id == row.id), ClosedWorker(row))
            if isinstance(observed, UncertainWorker):
                return observed
            if isinstance(observed, ProcessUnknownWorker):
                return _uncertain(row, observed.reason)
            if isinstance(observed, (OpenWorker, StoppedWorker)):
                permission = can_close(observed, lock=held, park=park)
                if isinstance(permission, Kept):
                    return permission
                if isinstance(park, ParkWaitingPass):
                    assert isinstance(observed, OpenWorker)
                    try:
                        launch = _parked_launch(observed, client)
                    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                        return _uncertain(row, str(error))
                    if not progress_history.record_worker_park(park.run, row.id, park.instance, park.stage, launch=launch):
                        return Kept("the worker pass changed before parking")
                if not client.close_terminal_pane(observed.pane, observed.terminal):
                    return _uncertain(row, "pane close is incomplete")
            if isinstance(park, ParkWaitingPass) and worker_run(row, record=record) == park.run:
                passed = worker_pass(row, park.run, record=record)
                saved = progress_history.parked_worker_launch(passed)
                if (passed.get("instance_id") == park.instance and passed.get("parked_completion_id") == park.stage
                        and isinstance(saved, progress_history.ParkedWorkerLaunch) and saved.thread == row.current_session):
                    fields = pass_recorder.object_dict(passed.get("parked_launch")) or {}
                    terminal = _text(fields, "terminal_id")
                    if (isinstance(observed, ClosedWorker) and terminal
                            and any(_text(item, "terminal_id") in ("", terminal) for item in read.panes)):
                        return _uncertain(row, "the parked terminal's closure is unconfirmed")
                    if not isinstance(observed, ClosedWorker) or terminal:
                        confirm = cast(Callable[[Path, staff.StaffRow, dict[str, object]], None],
                                       import_module("scripts.agents.detached_runs").confirm_worker_park)
                        confirm(park.run, row, passed)
            _retire_launch(row, client, record)
            _layout(parent, evidence)
            return Closed()


def close_canceled_worker(run: Path, identity: StaffId, instance: str) -> None:
    """Close the idle pane only if the canceled pass is still current."""
    try:
        record = staff.snapshot()
        row = record.by_id(identity)
        if row is None or base_kind(row.kind) != "worker":
            return
        parent = record.parent_of(row)
        if parent is None:
            return
        name = WorkerName.parse(row.name)
        with worker_lock(parent.id, name, blocking=True) as hold:
            if isinstance(hold, Kept) or not hold.owns(row) or worker_run(row) != run:
                return
            current = worker_pass(row, run)
            if current.get("instance_id") != instance or current.get("status") != "canceled":
                return
            with redirect_stderr(io.StringIO()) as diagnostics:
                closed = close(parent.id, name, lock=hold)
            if isinstance(closed, Closed):
                _ = sys.stderr.write(diagnostics.getvalue())
                return
            reason = closed.blocker if isinstance(closed, Kept) else closed.reason
            print(f"anomaly: {row.name}: canceled pane kept: {' '.join(reason.splitlines())}", file=sys.stderr)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError,
            staff.StaffRefused, staff.StaffUnreadable) as error:
        print(f"anomaly: {identity}: canceled pane close failed: {' '.join(str(error).splitlines())}",
              file=sys.stderr)


def forget_restart(row: staff.StaffRow) -> None:
    """Remove a suspended worker from the restart record: a restart never starts it."""
    try:
        shutdown_record.forget([str(row.id)])
    except (OSError, ValueError) as error:
        print(f"{row.name}: restart record anomaly: {' '.join(str(error).split())}", file=sys.stderr)


def _layout_after_open(parent: StaffId, evidence: PaneEvidence, publish_lock_seconds: float) -> None:
    try:
        _layout(parent, evidence, layout_deadline=time.monotonic() + publish_lock_seconds)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"herdr {parent}: skipped worker layout. {' '.join(str(error).splitlines())}", file=sys.stderr)


def _layout(parent: StaffId, evidence: PaneEvidence, *, layout_deadline: float | Literal["no_wait"] = "no_wait") -> None:
    client = _client()
    parent_tabs = {_text(pane, "tab_id") for pane in evidence.scan.found.get(parent, [])} - {""}
    selected = {item.terminal for item in evidence.states if isinstance(item, (OpenWorker, StoppedWorker))
                and item.row.reports_to(parent) and any(_text(pane, "pane_id") == item.pane
                and _text(pane, "tab_id") in parent_tabs for pane in evidence.panes)}
    selected.update(evidence.layout_terminals)
    panes = client.panes()
    tabs = {pane.get("tab_id", "") for pane in panes if pane.get("terminal_id", "") in selected}
    for tab in tabs - {""}:
        key = hashlib.sha256(f"layout:{client.session}:{tab}".encode()).hexdigest()
        with ExitStack() as locks:
            try:
                _ = locks.enter_context(staff.slot_operation(key, "worker layout", layout_deadline=layout_deadline))
            except staff.StaffRefused as error:
                if layout_deadline == "no_wait":
                    raise
                holder = " ".join(error.holder.split()) or "an unknown process"
                print(f"herdr {client.session}:{tab}: skipped worker layout. The slot holder is {holder}.", file=sys.stderr)
                continue
            layout = herdr.json_object(client.socket_request("layout.export", tab_id=tab).get("layout"), "worker layout")
            terminals = {pane["pane_id"] for pane in panes
                         if pane.get("terminal_id", "") in selected and pane.get("tab_id", "") == tab}
            def balance(value: object, path: list[bool]) -> set[str]:
                node = herdr.json_object(value, "layout node")
                if node.get("type") == "pane":
                    return {_text(node, "pane_id")}
                first = balance(node.get("first"), [*path, False])
                second = balance(node.get("second"), [*path, True])
                leaves = first | second
                if node.get("direction") == "down" and leaves <= terminals and first and second:
                    ratio = len(first) / len(leaves)
                    if node.get("ratio") != ratio:
                        _ = client.socket_request("layout.set_split_ratio", pane_id=next(iter(terminals)), path=path, ratio=ratio)
                return leaves
            _ = balance(layout.get("root"), [])


def _result(result: WorkerStart | Closed | Kept) -> ExitCode:
    if isinstance(result, StartRefused):
        print(f"{result.reason.value}: {result.detail}", file=sys.stderr)
        return ExitCode.REFUSED
    if isinstance(result, AdmissionRefused):
        print(result.reason, file=sys.stderr)
        return ExitCode.REFUSED
    if isinstance(result, Kept):
        print(result.blocker, file=sys.stderr)
        return ExitCode.KEPT
    if isinstance(result, (UncertainWorker, ProcessUnknownWorker, IncompleteStart, UnpublishedWorker)):
        if isinstance(result, UnpublishedWorker):
            print(f"{result.cause}; {unpublished_cleanup_text(result)}", file=sys.stderr)
        elif isinstance(result, IncompleteStart):
            print(f"{result.row.name}: {result.reason}; retain the pane and retry", file=sys.stderr)
        return ExitCode.UNCERTAIN
    print("done")
    return ExitCode.OK


@final
class Arguments(argparse.Namespace):
    command: str = ""
    name: str = ""
    role: str = ""
    account: str = ""
    json: bool = False


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start-or-resume")
    _ = start.add_argument("name")
    _ = start.add_argument("--role", required=True)
    _ = start.add_argument("--account", default="")
    end = commands.add_parser("close")
    _ = end.add_argument("name")
    listing = commands.add_parser("list")
    _ = listing.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        record = staff.snapshot()
        owner = record.by_current_session(staff.runtime_id())
        if owner is None or base_kind(owner.kind) not in ("unit", "showrunner"):
            return _result(AdmissionRefused("caller is not a unit or showrunner"))
        if args.command == "list":
            states = observe(owner.id, record)
            fields = [{"name": item.row.name, "id": item.row.id, "state": type(item).__name__,
                       **({"pane": item.pane, "terminal": item.terminal} if isinstance(item, (OpenWorker, StoppedWorker, ProcessUnknownWorker)) else {})}
                      for item in states]
            if args.json:
                print(json.dumps(fields))
            else:
                for item in fields:
                    print(f"{item['name']} {item['state']}")
            return ExitCode.OK
        name = WorkerName.parse(args.name)
        if args.command == "close":
            if worker_admission.find_worker(record, owner.id, name.value) is None:
                return _result(AdmissionRefused(f"no worker named {name.value}"))
            return _result(close(owner.id, name))
        if quota_state.no_worker_mode():
            print(f"worker_panes.py: {quota_state.NO_WORKER_START}", file=sys.stderr)
            return ExitCode.REFUSED
        role = cast(WorkerRole, args.role)
        account = DestinationWorkerAccount(args.account) if args.account else ConfiguredWorkerAccount.CURRENT
        existing = worker_admission.find_worker(record, owner.id, name.value)
        configuration: models_registry.LaunchModelConfiguration | None = None

        def preflight_kind() -> Literal["claude", "codex"] | None:
            nonlocal configuration
            if role.startswith("astra-"):
                return resume_launch_kind(role, existing)
            try:
                snapshot = models_registry.launch_snapshot()
            except (OSError, ValueError, subprocess.SubprocessError):
                return None
            if models_registry.roles_configured(snapshot):
                configuration = snapshot
                return None
            return resume_launch_kind(role, existing, configuration=snapshot)

        if held := start_hold(preflight_kind, account):
            print(f"worker_panes.py: {held.refusal()}", file=sys.stderr)
            return ExitCode.REFUSED
        return _result(start_or_resume(owner.id, name, role, account=account, configuration=configuration))
    except recorder_state.OldRecorderState as error:
        print(error, file=sys.stderr)
        return ExitCode.UNCERTAIN
    except (staff.StaffUnreadable, staff.StaffRefused, OSError, ValueError, herdr_types.HerdrFailure) as error:
        print(f"anomaly: {error}; correct the evidence and retry", file=sys.stderr)
        return ExitCode.UNCERTAIN


if __name__ == "__main__":
    raise SystemExit(main())
