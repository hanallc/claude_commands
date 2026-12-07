#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Run one read-only Cargo judgment on an idle Mac mirror when it is available."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from functools import partial
from importlib import import_module
import fcntl
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from sys import platform as HOST_PLATFORM
import tempfile
from threading import Event, Lock
import time
import traceback
import uuid
from types import FrameType
from typing import TYPE_CHECKING, BinaryIO, Callable, Literal, Protocol, TextIO, TypedDict, assert_never, cast, final, override
from urllib.parse import quote


from scripts.build_queue import execution_identity
from scripts.aws_target import hana_protocol
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.mac_test import claim_state
from scripts.mac_test.claim_state import WAIT_CLAIM_CHECK_PREFIX, ClaimReleaseDeadline, WaitClaimCheck, claim_worktree_path
from scripts.mac_test.claim_state import MacRestartNotConfirmed
from scripts.mac_test.claim_state import pending_start_key as pending_start_key
if TYPE_CHECKING:
    from scripts.build_queue import admission_records as records, placement
else:
    class _DeferredPlacement:
        """Load placement types when an offload operation uses them."""

        def __getattr__(self, name: str) -> object:
            return cast(object, getattr(import_module("scripts.build_queue.placement"), name))

    placement = _DeferredPlacement()
from scripts.lib import cancellation, process_group
from scripts.lib import process_start as process_identity
from scripts.mac_test.abandoned_sessions import removal_script
from scripts.mac_test import fix_return
from scripts.mac_test.fix_return import FIX_NOT_RUN, FixResult
from scripts.build_hold import override_guard
from scripts.lib import copy_record
from scripts.lib.sizes import gib
from scripts.direct.step_selection import Pinned

if TYPE_CHECKING:
    from scripts.copies import copies
    from scripts.aws_target import hana_execution, hana_placement, hana_provider, hana_result, hana_transport
from scripts.direct import result_environment
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.display_text import display_field
from scripts.buildlog import treekey
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.buildlog import store
from scripts.buildlog import repository as buildlog_repository
from scripts.buildlog import transfer_bytes
from scripts.build_targets import target_config
from scripts.mac_test import eligibility, floor_claims, mac_transport, nextest_log
from scripts.mac_test.mac_transport import CommandOutput as CommandOutput
from scripts.mac_test.eligibility import (
    MacVerb,
    NonBusyMacDeclineReason,
    KnownRepository,
    DefaultMacSettings,
    SshConnectionSettings,
    OffloadConfig,
    IneligibleMacStep,
    step_kind as step_kind,
)
from scripts.lib import build_folders, git_files
from scripts.lib.atomic_file import sync_folder
from scripts.lib import free_space
from scripts.lib.mac_process_executable import MacProcessExecutable


# Version the mirrored repository's development shell exports on the Mac.
MACOSX_DEPLOYMENT_TARGET = "14.0"
MAC_NEXTTEST_SETUP_FAILURE = "mac_nextest_setup=failed"
# The build_targets.conf key: seconds an rsync copy may move no data before it fails.
STALL_TIMEOUT_KEY = "stall_timeout_seconds"
# The Mac cargo gate's links (scripts/mac_test/cargo_gate/bin) in the installed copy.
MAC_CARGO_GATE_BIN = "$HOME/.claude/scripts/mac_test/cargo_gate/bin"


MacDeclineReason = NonBusyMacDeclineReason | Literal["busy"]


class AllMirrors:
    """Every repository's mirror on the Mac."""


MirrorScope = KnownRepository | AllMirrors
ALL_MIRRORS = AllMirrors()


@dataclass(frozen=True)
class KnownTreeKey:
    """The value identifies the source tree."""
    value: str


@dataclass(frozen=True)
class UnavailableTreeKey:
    """The source tree key is unavailable."""


TreeKey = KnownTreeKey | UnavailableTreeKey
UNAVAILABLE_TREE_KEY = UnavailableTreeKey()


@dataclass(frozen=True)
class CopiedTree:
    """The copied tree retains its source tree key."""
    tree_key: TreeKey


@dataclass(frozen=True)
class TreeCopyFailed:
    """The detail describes a failed source tree copy."""
    detail: str = ""
    refusal: MirrorBusyRefusal | NoMirrorBusyRefusal = field(default_factory=lambda: NO_MIRROR_BUSY_REFUSAL)


def read_tree_key(directory: Path) -> TreeKey:
    if key := treekey.tree_key(str(directory)):
        return KnownTreeKey(key)
    return UNAVAILABLE_TREE_KEY


@dataclass(frozen=True)
class FetchFolder:
    """A plain repository-relative folder requested from this run."""

    value: str


@dataclass(frozen=True)
class NoFetch:
    """The caller requested no files from the Mac."""


NO_FETCH = NoFetch()


@dataclass(frozen=True)
class Fetched:
    """The fetched result holds its local path and size in KiB."""
    path: Path
    kib: int


@dataclass(frozen=True)
class FetchMissing:
    """The requested remote result folder is missing."""


@dataclass(frozen=True)
class FetchTooLarge:
    """The remote result size exceeds the configured fetch limit."""
    kib: int
    limit_mib: float


@dataclass(frozen=True)
class FetchFailed:
    """The reason explains why the result fetch failed."""
    reason: str


@dataclass(frozen=True)
class FetchDestinationOccupied(FetchFailed):
    """The local destination prevents any remote fetch work."""


@dataclass(frozen=True)
class FetchNotRun:
    """The result fetch did not run."""


FetchResult = Fetched | FetchMissing | FetchTooLarge | FetchFailed | FetchNotRun


@dataclass(frozen=True)
class PassedOnMac:
    """A completed Mac run with a successful test status."""

    seconds: float
    fetch: FetchResult = FetchNotRun()
    build_target_directory: str = ""
    fix: FixResult = FIX_NOT_RUN


@dataclass(frozen=True)
class FailedOnMac:
    """A completed Mac run with its nonzero test status."""

    status: int
    seconds: float
    fetch: FetchResult = FetchNotRun()


@dataclass(frozen=True)
class NoTestMatchedOnMac:
    """A completed Mac run whose filter selected no test."""

    seconds: float
    fetch: FetchResult = FetchNotRun()


@dataclass(frozen=True)
class LostMacRun:
    """A Mac run whose final test status was not received."""

    seconds: float
    detail: str = 'runner sent no final status'


@dataclass(frozen=True)
class MacRunOutage(LostMacRun):
    """The Mac connection ended and the run gave no verdict before the outage deadline."""

    outage_since: float = field(kw_only=True)


@dataclass(frozen=True)
class MacRunRestarted(LostMacRun):
    """The Mac restarted and the attempt gave no verdict."""

    detail: str = "restarted before the attempt gave a verdict"
    observed_at: float = field(kw_only=True)


@dataclass(frozen=True)
class MacCleanupUnconfirmed(LostMacRun):
    """The runner cannot confirm that the Mac claim can end."""


@dataclass(frozen=True)
class MacSetupFailurePendingCleanup(MacCleanupUnconfirmed):
    """The Mac reported a setup failure before the fixed folder lease ended."""

    detail: str = "nextest setup failed and its cleanup did not end"


@dataclass(frozen=True)
class HanaGuestEndedRun(LostMacRun):
    """The guest ended the attempt without an accepted compiler result."""


@dataclass(frozen=True)
class HanaCommandAdmissionRefused:
    """The Hana admission check refused the command."""
    reason: str
    seconds: float


def _no_refusal_settings() -> records.NoRefusalSettings:
    from scripts.build_queue import admission_records

    return admission_records.NoRefusalSettings()


@dataclass(frozen=True)
class DeclinedMacRun:
    """An attempt declined before a Mac test command began."""

    reason: NonBusyMacDeclineReason
    seconds: float
    detail: str = ""
    refusal_settings: records.RefusalSettings | records.NoRefusalSettings = field(default_factory=_no_refusal_settings)


@dataclass(frozen=True)
class MacFolderStateRefusal(DeclinedMacRun):
    """The folder holder did not supply a valid receipt."""

    reason: Literal["state"] = field(default="state", init=False)


@dataclass(frozen=True)
class WaitClaimAdoptionDeclined(DeclinedMacRun):
    """The claim child declined adoption and supplied a diagnostic."""

    reason: Literal["state"] = field(default="state", init=False)
    diagnostic: str = field(kw_only=True)


@dataclass(frozen=True)
class KnownMacJob:
    """The text identifies the job that holds the Mac."""
    what: str


@dataclass(frozen=True)
class MirrorProcessHolder(KnownMacJob):
    """The mirror check names the processes that use the checkout."""


class MirrorBusyCheck(Enum):
    """The mirror check that reported a busy refusal."""

    LEASE = "mirror lease"
    PROCESS = "mirror process check"
    UNREPORTED = ""

    @property
    def suffix(self) -> str:
        return f" ({self.value})" if self.value else ""


@dataclass(frozen=True)
class RecordedMirrorSession:
    """The last session recorded in the mirror."""

    session: str
    mirror_check: MirrorBusyCheck = MirrorBusyCheck.UNREPORTED


@dataclass(frozen=True)
class LostRunLeftovers:
    """Work from a lost run still holds the Mac."""


@dataclass(frozen=True)
class UnreadableMacHolder:
    """The Mac holder cannot be read."""

    mirror_check: MirrorBusyCheck = MirrorBusyCheck.UNREPORTED


MacHolder = KnownMacJob | RecordedMirrorSession | LostRunLeftovers | UnreadableMacHolder


@dataclass(frozen=True)
class BusyMacDecline:
    """The result records the Mac holder and any reported mirror check."""

    holder: MacHolder
    seconds: float

    @property
    def reason(self) -> Literal["busy"]:
        return "busy"


class MacRecoveryPending(BusyMacDecline):
    """The attempt keeps its claim until the Mac confirms recovery."""


def claim_holder(stdout: str) -> MacHolder:
    match = re.fullmatch(r"busy: (.+) since (?:[01][0-9]|2[0-3]):[0-5][0-9]\n?", stdout)
    return KnownMacJob(match.group(1)) if match is not None else UnreadableMacHolder()


_MIRROR_SESSION_PREFIX = "last recorded mirror session "
_MIRROR_PROCESS_PREFIX = "mirror processes: "
_LEFTOVERS_HOLDER_VALUE = "leftovers"
_UNREADABLE_HOLDER_VALUE = "unreadable"


def holder_value(holder: MacHolder) -> str:
    match holder:
        case MirrorProcessHolder(what=what):
            return _MIRROR_PROCESS_PREFIX + what
        case KnownMacJob(what=what):
            return what
        case RecordedMirrorSession(session=session, mirror_check=check):
            return f"{_MIRROR_SESSION_PREFIX}{session}{check.suffix}"
        case LostRunLeftovers():
            return _LEFTOVERS_HOLDER_VALUE
        case UnreadableMacHolder(mirror_check=check):
            return _UNREADABLE_HOLDER_VALUE + check.suffix
        case _:
            assert_never(holder)


def holder_from_value(value: str) -> MacHolder:
    if value.startswith(_MIRROR_PROCESS_PREFIX) and (detail := value.removeprefix(_MIRROR_PROCESS_PREFIX)):
        return MirrorProcessHolder(detail)
    if value == _LEFTOVERS_HOLDER_VALUE:
        return LostRunLeftovers()
    for check in MirrorBusyCheck:
        suffix = check.suffix
        if suffix and not value.endswith(suffix):
            continue
        text = value.removesuffix(suffix)
        if text == _UNREADABLE_HOLDER_VALUE:
            return UnreadableMacHolder(check)
        if text.startswith(_MIRROR_SESSION_PREFIX) and (session := text.removeprefix(_MIRROR_SESSION_PREFIX)):
            return RecordedMirrorSession(session, check)
    return KnownMacJob(value)


@dataclass(frozen=True)
class PassedOnTarget:
    """The remote step passed with this duration and build target directory."""
    seconds: float
    build_target_directory: str = ""


@dataclass(frozen=True)
class FailedOnTarget:
    """The remote step failed with this exit status and duration."""
    status: int
    seconds: float


@dataclass(frozen=True)
class UnclaimedMacRun:
    """The runner must acquire capacity before execution."""


@dataclass(frozen=True)
class MacClaimFromWait:
    """A live local process owns the reservation for transfer."""

    owner_pid: int
    identity: claim_state.ClaimIdentity
    submitting_session: claim_state.SubmittingSession


@dataclass(frozen=True)
class UnresolvedLeftoverCount:
    """Process evidence cannot establish the number of remaining processes."""


class ReadAttemptRepository:
    """Read the repository key when recording the attempt."""


READ_ATTEMPT_REPOSITORY = ReadAttemptRepository()


@dataclass
class AttemptEvidence:
    """Observed completion and ownership for one SSH attempt."""

    slot: int = 0
    completion: Literal["confirmed", "missing"] = "missing"
    cleanup: Literal["confirmed", "unconfirmed"] = "unconfirmed"
    unresolved_count: int | UnresolvedLeftoverCount = UnresolvedLeftoverCount()
    evidence_at: float = 0.0
    repository_key: str | ReadAttemptRepository = READ_ATTEMPT_REPOSITORY
    traffic: transfer_bytes.TransferLedger = field(default_factory=transfer_bytes.TransferLedger)
    execution: execution_identity.ExecutionEvidence = field(default_factory=lambda: execution_identity.ExecutionNotStarted())
    launch_authorized: bool = False
    provider: placement.ProviderClaimReference | placement.NoProviderClaim = field(default_factory=lambda: placement.NoProviderClaim())


MacOffloadResult = (
    PassedOnMac | FailedOnMac | PassedOnTarget | FailedOnTarget | NoTestMatchedOnMac | LostMacRun | DeclinedMacRun
    | BusyMacDecline | HanaCommandAdmissionRefused
)


@dataclass(frozen=True)
class ResultFile:
    """The wire-result destination requested by verify.sh."""

    path: Path


class NoResultFile:
    """A caller that did not request a wire-result file."""


ResultDestination = ResultFile | NoResultFile
NO_RESULT_FILE = NoResultFile()


@dataclass(frozen=True)
class NoPriorMacDecline:
    """This call has not shown a busy or blocked decline for this target."""


@dataclass(frozen=True)
class PriorMacDecline:
    """The decline already shown by this target's previous attempt."""

    reason: Literal["busy", "blocked"]


LastMacDecline = NoPriorMacDecline | PriorMacDecline
NO_PRIOR_MAC_DECLINE = NoPriorMacDecline()


@dataclass(frozen=True)
class RepositoryWorkingTree:
    """The remote source comes from the repository worktree."""


@dataclass(frozen=True)
class StagedDocSnapshot:
    """The remote documentation source comes from this staged snapshot root."""
    root: Path


MacSource = RepositoryWorkingTree | StagedDocSnapshot


@dataclass(frozen=True)
class DirectOffloadRequest:
    """A direct caller must submit its pinned destination before execution."""


@dataclass(frozen=True)
class AssignedOffloadRequest:
    """The remote request holds its placement assignment."""
    assignment: placement.PlacementAssignment


@dataclass(frozen=True)
class SettledDispatchOperations:
    """The adapter has no unfinished claim or start child."""


@dataclass(frozen=True)
class PendingClaimOperation:
    """The adapter must collect its local claim child before cleanup."""


@dataclass(frozen=True)
class PendingStartOperation:
    """The remote start has no acknowledgement and can still arrive."""


@dataclass(frozen=True)
class AcknowledgedStartOperation:
    """The remote command acknowledged execution; its local child still runs."""


@dataclass(frozen=True)
class PendingHanaOperation:
    """The Hana lifecycle or command still owns its exact provider claim."""
    outcome: placement.AttemptOutcome = field(default_factory=lambda: placement.AttemptOutcomeUnavailable(
        'The Hana dispatch or cleanup remains unresolved'))
    reason: str = 'The Hana claim remains retained'


@dataclass(frozen=True)
class NoHanaSettlement:
    """This controller has no settled Hana outcome."""


@dataclass(frozen=True)
class HanaCommandOutput:
    stdout: bytes = b''
    stderr: bytes = b''


@dataclass(frozen=True)
class OffloadRecordWrite:
    """One record write and the name to print if it fails."""
    name: str
    write: Callable[[], object]


@dataclass(frozen=True)
class ClaimReleaseConfirmed:
    """The provider confirmed release of this exact claim."""


@dataclass(frozen=True)
class ClaimReleaseUnconfirmed:
    """The reason explains why claim release is unconfirmed."""
    reason: str


@dataclass(frozen=True)
class StartSettled:
    """The remote start has settled with this cleanup result."""
    leftovers: LeftoverCheckResult


@dataclass(frozen=True)
class StartUnsettled:
    """The remote start remains unsettled with a reason and cleanup result."""
    reason: str
    leftovers: LeftoverCheckResult


def pending_start_path(target: str, identity: claim_state.ClaimIdentity, *, scope_key: str = "run") -> Path:
    return claim_state.pending_start_path(claim_state.state_paths(target), identity, scope_key=scope_key)


MIRROR_OBSERVATION_ONLY = "mirror-observation-only"


def mirror_observation_required(path: Path) -> bool:
    """Check if a pending start permits only observation of mirror processes."""
    try:
        return path.read_text(encoding="ascii") == MIRROR_OBSERVATION_ONLY
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        return True


def forget_settled_start(path: Path) -> None:
    """Keep the observation restriction until release removes the claim."""
    if not mirror_observation_required(path):
        path.unlink(missing_ok=True)


def start_fence_directory(target: str) -> Path:
    """Name the remote directory for all claim scopes on a target."""
    state = (Path(".local/state/mac-test") if target in ("", "mac")
             else Path(".local/state/build-targets") / target)
    return state / "dispatch-fences"


def start_fence_relative(identity: claim_state.ClaimIdentity, target: str, *, scope_key: str = "run") -> Path:
    scope, _, _ = scope_key.partition("/")
    return start_fence_directory(target) / scope / claim_state.start_fence_name(identity, scope_key)


MAC_MACHINE_ID_PROGRAM = r'''import re, subprocess

def mac_machine_id(timeout):
    try:
        result = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                capture_output=True, check=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    matches = re.findall(rb'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]+)"', result.stdout)
    return matches[0].decode().lower() if len(matches) == 1 else ""
'''

REPORT_MAC_MACHINE_ID = '''machine_id = mac_machine_id(float(sys.argv[-1]))
if machine_id:
    print("dispatch_mac_id=" + machine_id)
'''

MAC_BOOT_SESSION_PROGRAM = '''def mac_boot_session_uuid(timeout):
    try:
        result = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"],
                                capture_output=True, check=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.decode(errors="replace").strip()
'''

REPORT_MAC_ATTEMPT_BOOT = MAC_BOOT_SESSION_PROGRAM + '''timeout = float(sys.argv[-1]) / 2
machine_id = mac_machine_id(timeout)
if machine_id:
    print("dispatch_mac_id=" + machine_id)
    boot_session_uuid = mac_boot_session_uuid(timeout)
    if boot_session_uuid:
        print("dispatch_mac_boot=" + boot_session_uuid)
'''


FENCE_HOLDER_PROGRAM = '''import os, subprocess

def fence_holders(path, timeout=None):
    try:
        path.stat()
    except FileNotFoundError:
        return {}
    arguments = ["lsof", "-n", "-P", "-a", "-u", str(os.getuid()), "-d", "8", "-F0pc", str(path)]
    with subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as probe:
        try:
            output, errors = probe.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            probe.kill()
            raise OSError("the start fence holder check timed out")
        if probe.returncode == 1 and not output and not errors:
            return {}
        if probe.returncode != 0 or errors:
            raise OSError("lsof could not inspect the start fence")
        excluded = {str(pid).encode() for pid in (0, os.getpid(), os.getppid(), probe.pid)}
    holders = {}
    pid = b""
    for field in output.split(b"\\0"):
        field = field.lstrip(b"\\n")
        if field.startswith(b"p"):
            pid = field[1:]
            if pid.isdigit() and pid not in excluded:
                holders[pid] = "(unknown command)"
        elif field.startswith(b"c") and pid in holders:
            command = field[1:].decode(errors="replace")
            command = "".join(char if char.isprintable() else " " for char in command).strip()
            if command:
                holders[pid] = command
    return holders
'''


STOP_FENCE_GROUPS_PROGRAM = FENCE_HOLDER_PROGRAM + '\n' + process_group.process_group_signal_source() + '''
import ctypes, errno, pathlib, signal, sys, time

path = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
PROC_PGRP_ONLY = 2
PROC_PIDTBSDINFO = 3
SZOMB = 5

class ProcessInfo(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32), ("status", ctypes.c_uint32),
                ("exit_status", ctypes.c_uint32), ("pid", ctypes.c_uint32),
                ("parent_pid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
                ("gid", ctypes.c_uint32), ("real_uid", ctypes.c_uint32),
                ("real_gid", ctypes.c_uint32), ("saved_uid", ctypes.c_uint32),
                ("saved_gid", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
                ("command", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
                ("file_count", ctypes.c_uint32), ("group_id", ctypes.c_uint32),
                ("job_count", ctypes.c_uint32), ("terminal", ctypes.c_uint32),
                ("terminal_group", ctypes.c_uint32), ("nice", ctypes.c_int32),
                ("start_seconds", ctypes.c_uint64), ("start_microseconds", ctypes.c_uint64)]

def process_member(library, pid):
    info = ProcessInfo()
    size = ctypes.sizeof(info)
    ctypes.set_errno(0)
    if library.proc_pidinfo(pid, PROC_PIDTBSDINFO, 1, ctypes.byref(info), size) != size:
        error = ctypes.get_errno()
        if error in (errno.ESRCH, errno.ENOENT):
            return None
        raise OSError(error, "cannot read the start fence process identity")
    if info.status == SZOMB:
        return None
    return info.group_id, info.start_seconds, info.start_microseconds

def group_members(library, group, holders):
    ctypes.set_errno(0)
    size = library.proc_listpids(PROC_PGRP_ONLY, group, None, 0)
    if size <= 0:
        raise OSError(ctypes.get_errno(), "cannot list the start fence process group")
    pid_size = ctypes.sizeof(ctypes.c_int)
    pids = (ctypes.c_int * (size // pid_size + 32))()
    capacity = ctypes.sizeof(pids)
    ctypes.set_errno(0)
    used = library.proc_listpids(PROC_PGRP_ONLY, group, pids, capacity)
    error = ctypes.get_errno()
    if error or not 0 <= used < capacity:
        raise OSError(error, "cannot list the complete start fence process group")
    members = {}
    unreadable = []
    for pid in pids[:used // pid_size]:
        if pid <= 0:
            continue
        try:
            member = process_member(library, pid)
        except OSError as error:
            member = holders.get(pid)
            if member is None:
                unreadable.append(f"start fence process group {group}, PID {pid}: {error}")
        if member is not None and member[0] == group:
            members[pid] = member
    return members, unreadable

def signal_if_member(library, group, members, number, errors, *, unreadable=()):
    unresolved = []
    for pid, member in members.items():
        try:
            current = process_member(library, pid)
        except OSError as error:
            unresolved.append(f"start fence process group {group}, PID {pid}, {number.name}: {error}")
            continue
        if current != member:
            continue
        try:
            # Before TERM or KILL, a checked member can exit or leave after the identity check.
            # The signal can then reach only new children or a group that reused the ID.
            # Signals to single PIDs also risk PID reuse and miss later children.
            send_process_group(group, number)
        except ProcessLookupError:
            return False
        except (OSError, ValueError) as error:
            errors.append(f"start fence process group {group}, {number.name}: {error}")
            break
        return True
    errors.extend(unreadable)
    errors.extend(unresolved)
    return False

def stop_fence_groups():
    holders = fence_holders(path)
    if not holders:
        return []
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    candidates = {}
    unknown_groups = {}
    for pid in holders:
        try:
            candidates[pid] = process_member(library, int(pid))
        except OSError as error:
            unknown_groups[pid] = error
    current_holders = fence_holders(path)
    errors = []
    for pid, error in unknown_groups.items():
        try:
            if process_member(library, int(pid)) is None:
                continue
        except OSError:
            pass
        errors.append(f"start fence holder PID {int(pid)}: {error}")
    groups = {}
    for pid in current_holders:
        if (member := candidates.get(pid)) is not None:
            groups.setdefault(member[0], {})[int(pid)] = member

    signalled = {}
    for group, holders in groups.items():
        if group <= 1 or group == os.getpgrp():
            errors.append(f"start fence process group {group}: the holder has no separate process group")
            continue
        try:
            members, unreadable = group_members(library, group, holders)
        except OSError as error:
            errors.append(f"start fence process group {group}: {error}")
            members, unreadable = holders, []
        # The original holder confirms the group after the member scan.
        original_holders = {}
        for pid, member in holders.items():
            if members.get(pid) == member:
                original_holders[pid] = member
        if signal_if_member(library, group, original_holders, signal.SIGTERM, errors, unreadable=unreadable):
            signalled[group] = members, unreadable
    if signalled:
        time.sleep(1)
        killed = False
        for group, (members, unreadable) in signalled.items():
            if signal_if_member(library, group, members, signal.SIGKILL, errors, unreadable=unreadable):
                killed = True
        if killed:
            time.sleep(1)
    return errors

try:
    errors = stop_fence_groups()
except OSError as error:
    sys.exit(str(error))
if errors:
    sys.exit("\\n".join(errors))
'''


def start_fence_reason(identity: claim_state.ClaimIdentity, output: str) -> str | None:
    key = pending_start_key(identity)
    lines = output.splitlines()
    if f"dispatch_start_settled={key}" in lines:
        return None
    mac_pending = f"dispatch_start_pending_mac={key}" in lines
    if not mac_pending and f"dispatch_start_pending={key}" not in lines:
        return "the remote start fence gave no answer"
    prefix = f"dispatch_start_holder={key} "
    holders = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
    if holders:
        return "the remote start fence is held by " + ", ".join(holders)
    if mac_pending:
        return "the remote start fence is held; the holder check gave no answer"
    return "the remote start fence is held"


def clean_start_fences_command(identity: claim_state.ClaimIdentity, target: str, *, scope_key: str = "run") -> str:
    """Remove inactive fences from older claims in this exact provider scope."""
    encoded = str(start_fence_relative(identity, target, scope_key=scope_key)).encode().hex()
    program = '''import fcntl, pathlib, sys
base = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
for path in base.parent.glob("*.lock"):
    if path == base.with_suffix(".lock") or path.with_suffix(".folder").exists():
        continue
    try:
        with path.open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if not path.with_suffix(".folder").exists():
                path.unlink(missing_ok=True)
    except FileNotFoundError:
        continue
for suffix in (".verdict", ".verdict.new"):
    for path in base.parent.glob("*" + suffix):
        old_base = path.with_name(path.name.removesuffix(suffix))
        if old_base != base and not old_base.with_suffix(".lock").exists():
            path.unlink(missing_ok=True)
'''
    return shlex.join(["python3", "-c", program, encoded])


def prepare_start_fence_command(identity: claim_state.ClaimIdentity, target: str, *, scope_key: str = "run",
                                machine_id_timeout: float | None = None) -> str:
    """Create the start identity before the probe acknowledges preparation."""
    encoded = str(start_fence_relative(identity, target, scope_key=scope_key)).encode().hex()
    program = '''import pathlib, sys
base = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
base.parent.mkdir(parents=True, exist_ok=True)
base.with_suffix(".lock").touch()
'''
    arguments = [encoded]
    if machine_id_timeout is not None:
        program = MAC_MACHINE_ID_PROGRAM + program + REPORT_MAC_ATTEMPT_BOOT
        arguments.append(str(machine_id_timeout))
    return shlex.join(["python3", "-c", program, *arguments])


@dataclass(frozen=True)
class CommandTimeLimit:
    """Maximum seconds allowed for one child command."""

    seconds: float


class NoCommandTimeLimit:
    """A child command allowed to run until it completes."""


NO_COMMAND_TIME_LIMIT = NoCommandTimeLimit()


def start_fence_command(identity: claim_state.ClaimIdentity, target: str, *, settle: bool = False,
                        scope_key: str = "run", report_holders: bool = False,
                        leftover_observation: tuple[str, float, str] | None = None,
                        fence_wait: CommandTimeLimit | NoCommandTimeLimit = NO_COMMAND_TIME_LIMIT,
                        restart: MacAttemptRestarted | MacRestartNotConfirmed = claim_state.MAC_RESTART_NOT_CONFIRMED,
                        ) -> str:
    """Use the prepared identity without permitting recreation after release."""
    key = pending_start_key(identity)
    relative = str(start_fence_relative(identity, target, scope_key=scope_key))
    encoded = relative.encode().hex()
    if settle:
        pending = '        print("dispatch_start_pending=" + sys.argv[2], flush=True)\n'
        if report_holders:
            holder_timeout = ", remaining()" if leftover_observation is not None else ""
            pending = '''        print("dispatch_start_pending_mac=" + sys.argv[2], flush=True)
        try:
            for pid, command in fence_holders(path''' + holder_timeout + ''').items():
                print("dispatch_start_holder=" + sys.argv[2] + " " + pid.decode() + " " + command, flush=True)
        except OSError:
            pass
'''
        boot_program = MAC_BOOT_SESSION_PROGRAM if isinstance(restart, MacAttemptRestarted) else ""
        boot_guard = '''if mac_boot_session_uuid(remaining()).lower() != sys.argv[6]:
    sys.exit("the Mac boot changed before cleanup")
''' if boot_program else ""
        observation = MAC_MACHINE_ID_PROGRAM + boot_program + '''import os, pathlib, re, sys, time

deadline = time.monotonic() + float(sys.argv[4])

def remaining():
    return max(0.0, deadline - time.monotonic())

machine_id = mac_machine_id(remaining())
print("dispatch_mac_id=" + machine_id, flush=True)
if machine_id != sys.argv[5]:
    sys.exit(0)
''' + boot_guard + '''

def check_leftovers():
    if saved_folder and len(sys.argv) > 6 and sys.platform == "darwin" and isinstance(folder, RecordedOffloadCheckout):
        return
    observation = bytes.fromhex(sys.argv[3]).decode()
    try:
        result = subprocess.run(["sh", "-c", observation], capture_output=True,
                                check=False, timeout=remaining())
    except subprocess.TimeoutExpired:
        sys.exit("the mirror check timed out")
    if result.returncode != 0 or result.stderr:
        sys.stderr.buffer.write(result.stderr)
        sys.stderr.buffer.write(result.stdout)
        sys.exit(1)
    if result.stdout != b"leftovers=0\\nrc=0\\n":
        if re.fullmatch(rb"leftovers=[1-9][0-9]*\\nrc=0\\n", result.stdout):
            sys.stdout.buffer.write(result.stdout)
            sys.exit(0)
        sys.stderr.buffer.write(result.stdout)
        sys.exit(1)

def clear_folder():
    try:
        if saved_folder:
            clear_saved_folder(record, folder, timeout=remaining())
        elif os.path.lexists(record_path):
            raise BlockingIOError(f"{record_path}: a saved build folder appeared")
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit("the saved build folder could not be cleared")
''' if leftover_observation is not None else ""
        missing = ('''    check_leftovers()
    if os.path.lexists(path):
        sys.exit(1)
    clear_folder()
    print("dispatch_start_missing=" + sys.argv[2], flush=True)
    print("leftovers=0\\nrc=0", flush=True)
''' if leftover_observation is not None else '''    print("dispatch_start_settled=" + sys.argv[2], flush=True)
''')
        remove = ('''    check_leftovers()
    if not os.path.samestat(path.lstat(), os.fstat(lock.fileno())):
        sys.exit(1)
    clear_folder()
    path.unlink()
''' if leftover_observation is not None else '''    path.unlink(missing_ok=True)
''')
        settle_program = '''try:
    lock = path.open("r")
except FileNotFoundError:
''' + missing + '''\
    sys.exit(0)
with lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
''' + pending + '''\
        sys.exit(0)
''' + remove + '''\
    print("dispatch_start_settled=" + sys.argv[2], flush=True)
''' + ('''    print("leftovers=0\\nrc=0", flush=True)
''' if leftover_observation is not None else "")
        program = (FENCE_HOLDER_PROGRAM if report_holders else "") + '''import fcntl, pathlib, sys
base = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
path = base.with_suffix(".lock")
'''
        if leftover_observation is not None:
            from textwrap import indent

            program += '''import os

record_path = base.with_suffix(".folder")
saved_folder = os.path.lexists(record_path)
if saved_folder and sys.orig_argv[3:] == sys.argv[1:]:
    shim = str(pathlib.Path.home() / ".claude/scripts/lib/py")
    os.execv(shim, [shim, "-c", *sys.orig_argv[2:]])
'''
            program += observation + '''from contextlib import nullcontext

scope = nullcontext(None)
if saved_folder:
    from scripts.mac_test.offload import RecordedOffloadCheckout, SavedOffloadFolder, clear_saved_folder, hold_saved_folder_names

    record = SavedOffloadFolder(record_path)
    scope = hold_saved_folder_names(record)
with scope as folder:
'''
            settle_program = indent(settle_program, "    ")
        arguments = ["python3", "-c", program + settle_program, encoded, key]
        if leftover_observation is not None:
            script, timeout, machine_id = leftover_observation
            arguments.extend((script.encode().hex(), str(timeout), machine_id))
            if isinstance(restart, MacAttemptRestarted):
                arguments.append(restart.boot.session_uuid)
        return shlex.join(arguments)
    acquire = '''import time
deadline = time.monotonic() + float(sys.argv[3])
while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        sys.exit("the dispatch fence wait timed out")
    try:
        fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        time.sleep(min(0.05, remaining))
''' if isinstance(fence_wait, CommandTimeLimit) else "fcntl.flock(8, fcntl.LOCK_EX)\n"
    program = '''import fcntl, os, pathlib, sys
base = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
''' + acquire + '''\
try:
    current = base.with_suffix(".lock").stat()
except FileNotFoundError:
    current = None
opened = os.fstat(8)
matches = current is not None and (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)
if not matches:
    print("dispatch_start_settled=" + sys.argv[2], flush=True)
    sys.exit(75)
'''
    lock = shlex.quote(relative + ".lock")
    missing = start_fence_command(identity, target, settle=True, scope_key=scope_key)
    limit = [str(fence_wait.seconds)] if isinstance(fence_wait, CommandTimeLimit) else []
    return (f'if [ ! -f "$HOME"/{lock} ]; then {missing}; exit 75; fi\n'
            + f'exec 8<"$HOME"/{lock} || exit 75\n'
            + shlex.join(["python3", "-c", program, encoded, key, *limit]) + " || exit 75\n")


MAC_VERDICT_REPORTER = r'''import pathlib, sys

home = pathlib.Path.home()
relative, key, status = sys.argv[1:4]
if status == "nextest":
    sys.path.insert(0, str(home / ".claude"))
    from scripts.mac_test import nextest_log
    limits = nextest_log.NextestOutputLimits(int(sys.argv[4]), int(sys.argv[5]))
    exit_status = nextest_log.run_logged(sys.argv[6:], limits, sys.stdout.buffer)
    status = "setup" if exit_status is None else str(exit_status)
verdict = "mac_nextest_setup=failed" if status == "setup" else "mac_exit=" + status
line = "dispatch_mac_verdict=" + key + " " + verdict + "\n"
path = (home / relative).with_suffix(".verdict")
try:
    staged = path.with_suffix(".verdict.new")
    staged.write_text(line, encoding="ascii")
    staged.replace(path)
except OSError:
    pass
print(line + verdict, flush=True)
'''


@dataclass(frozen=True)
class NativeMacVerdictChannel:
    """The trusted verdict marker and saved verdict for one Mac attempt."""

    fence: Path
    key: str

    @property
    def prefix(self) -> str:
        return f"dispatch_mac_verdict={self.key} "

    def reporter(self) -> str:
        return ('"$HOME/.claude/scripts/lib/py" -B '
                + shlex.join(["-c", MAC_VERDICT_REPORTER, str(self.fence), self.key]))


DISPATCH_FENCE_DESCRIPTORS = floor_claims.MIRROR_LEASE_FDS
INHERIT_DISPATCH_FENCE = f'export {DISPATCH_FENCE_DESCRIPTORS}="${{{DISPATCH_FENCE_DESCRIPTORS}:+${DISPATCH_FENCE_DESCRIPTORS},}}8"\n'


def dispatch_fence_setup(identity: claim_state.ClaimIdentity, target: str, scope_key: str, *,
                         fence_wait: CommandTimeLimit | NoCommandTimeLimit = NO_COMMAND_TIME_LIMIT) -> str:
    """Require the current fence and any fixed folder record."""
    setup = start_fence_command(identity, target, scope_key=scope_key, fence_wait=fence_wait)
    if isinstance(offload_fixed_folder.get(), HeldOffloadFolder):
        record = fixed_folder_record(identity, target, scope_key)
        setup += f"test -f {remote_home_path(str(record.path))} || exit 75\n"
    return setup


def fenced_start_command(identity: claim_state.ClaimIdentity, target: str, command: str, *,
                         scope_key: str = "run", retain_fence: bool = False) -> str:
    """Run under the dispatch fence. Retire it after the last command."""
    setup = dispatch_fence_setup(identity, target, scope_key)
    settle = ("" if retain_fence else
              start_fence_command(identity, target, settle=True, scope_key=scope_key) + "\n")
    return (setup + clean_start_fences_command(identity, target, scope_key=scope_key) + " || exit 75\n"
            + "(\n" + INHERIT_DISPATCH_FENCE + command + "\n)\ndispatch_status=$?\nexec 8<&-\n"
            + settle + 'exit "$dispatch_status"')


@dataclass(frozen=True)
class OffloadRequest:
    """One Mac verb, its arguments and the metadata sent with it.

    nextest_words keeps the existing caller API; it holds arguments for any verb.
    """

    repo_root: Path
    package: str
    call_id: str
    result: ResultDestination
    nextest_words: tuple[str, ...]
    owner: str
    holder_session: str
    last_decline: LastMacDecline = NO_PRIOR_MAC_DECLINE
    copy: bool = False
    verb: MacVerb = "nextest"
    source: MacSource = RepositoryWorkingTree()
    target: str = ""
    slot: int = 1
    admission: UnclaimedMacRun | MacClaimFromWait = UnclaimedMacRun()
    environment: tuple[tuple[str, str], ...] = ()
    fetch: FetchFolder | NoFetch = NO_FETCH
    repository_scope: copy_record.RepositoryScope = copy_record.ALL_REPOSITORIES
    kind: str = ""
    placement: DirectOffloadRequest | AssignedOffloadRequest = DirectOffloadRequest()
    run_id: str = ""

    @property
    def source_root(self) -> Path:
        return self.source.root if isinstance(self.source, StagedDocSnapshot) else self.repo_root


@dataclass(frozen=True)
class ProbeSnapshot:
    """Mac availability values returned by one remote probe."""

    free_gib: float
    hostname: str


@dataclass(frozen=True)
class MacMirrorProcess:
    """One process in a checkout that the claim uses."""

    pid: int
    start_time: str


@dataclass(frozen=True)
class SavedMacProbeOrigin:
    """The mirror root and machine ID recorded together for a claim."""

    mirror_root: MacMirrorRoot
    machine_id: str


@dataclass(frozen=True)
class LegacyMacProbeOrigin:
    """A claim that uses the configured mirror root and has no saved machine ID."""


@dataclass(frozen=True)
class MacClaimProbe:
    """The checkout paths and origin for one claim."""

    mirror: str
    folder: SavedOffloadFolder
    origin: SavedMacProbeOrigin | LegacyMacProbeOrigin = LegacyMacProbeOrigin()


@dataclass(frozen=True)
class MacClaimIdle:
    """The probe checked all checkouts for the claim and found no process."""


@dataclass(frozen=True)
class MacHostProbeSnapshot:
    """Disk space and completed claim scans from one SSH command."""

    disk: ProbeSnapshot
    claims: dict[MacClaimProbe, MacMirrorProcess | MacClaimIdle]


@dataclass(frozen=True)
class LeftoversEnded:
    """Both selectors completed and found no remaining remote work."""


@dataclass(frozen=True)
class LeftoversRemain:
    """The cleanup found remaining work with this count or an unresolved count."""
    count: int | UnresolvedLeftoverCount


@dataclass(frozen=True)
class LeftoverCheckFailed:
    """The reason explains why the cleanup check failed."""
    reason: str


LeftoverCheckResult = LeftoversEnded | LeftoversRemain | LeftoverCheckFailed


class CommandTimedOut:
    """A command that exceeded its assigned time."""


class CommandCouldNotStart:
    """A command whose process could not be created."""


CapturedCommandResult = CommandOutput | CommandTimedOut | CommandCouldNotStart
COMMAND_TIMED_OUT = CommandTimedOut()
COMMAND_COULD_NOT_START = CommandCouldNotStart()


@dataclass(frozen=True)
class FreshMacClaim:
    """New capacity with no remote job started under it."""

    slot: int = 1


class LegacyWaitClaimReleased:
    """The claim child retired a reservation whose assigned repository changed."""


@dataclass(frozen=True)
class TakenOverMacClaim:
    """Capacity inherited from a lost job on the host in the claim's reply."""

    host: str
    slot: int = 1


@dataclass(frozen=True)
class TakeoverHostUnreadable:
    """A takeover reply that cannot name the host for its leftover check."""


@dataclass(frozen=True)
class MacClaimNotConfirmed:
    """A refusal or failed call that supplies no confirmed claim to release."""

    reason: MacDeclineReason
    stdout: str
    stderr: str


class NoWaitClaimCheck:
    """The claim child reported no known adoption check."""


@dataclass(frozen=True)
class MacClaimChildRefusal(MacClaimNotConfirmed):
    reason: Literal["state", "busy"]
    status: int
    check: WaitClaimCheck | NoWaitClaimCheck


MacClaimAnswer = FreshMacClaim | LegacyWaitClaimReleased | TakenOverMacClaim | TakeoverHostUnreadable | MacClaimNotConfirmed


class IgnoredPathListingFailed:
    """Git did not provide the repository's ignored paths."""


IgnoredPathListingResult = tuple[str, ...] | IgnoredPathListingFailed
IGNORED_PATH_LISTING_FAILED = IgnoredPathListingFailed()


CommandDeadline = CommandTimeLimit | ClaimReleaseDeadline | NoCommandTimeLimit


class IdleProcess:
    """No child process is active."""


@dataclass(frozen=True)
class RunningProcess:
    """The child process currently owned by the runner."""

    process: subprocess.Popen[str] | subprocess.Popen[bytes]

    def kill(self) -> None:
        self.process.kill()


class RunningProcessGroup(RunningProcess):
    """The child leads its own process group."""

    @override
    def kill(self) -> None:
        with suppress(ProcessLookupError):
            process_group.send_process_group(self.process.pid, signal.SIGKILL)


class NoClaimInterrupt:
    """No signal arrived while the local claim was completing."""


NO_CLAIM_INTERRUPT = NoClaimInterrupt()


@dataclass
class LocalClaimAttempt:
    """A local claim whose answer is retained before a signal takes effect."""

    answer: MacClaimAnswer = MacClaimNotConfirmed("state", "", "")
    interruption: NoClaimInterrupt | OffloadInterrupted = NO_CLAIM_INTERRUPT
    process: IdleProcess | RunningProcess = field(default_factory=IdleProcess)


ActiveProcess = IdleProcess | RunningProcess | LocalClaimAttempt
IDLE_PROCESS = IdleProcess()


@dataclass(frozen=True)
class MeasuredCleanupSize:
    """The target size measured before removal, in KiB."""

    kib: int


@dataclass(frozen=True)
class CleanupSizeNotMeasured:
    """The target size could not be measured before removal."""


@dataclass(frozen=True)
class CleanupDone:
    """The remote mirror's build output was removed."""

    size: MeasuredCleanupSize | CleanupSizeNotMeasured
    free_gib: float


@dataclass(frozen=True)
class CleanupRemovedWithoutFacts:
    """The remote output was removed without size or free-space facts."""


@dataclass(frozen=True)
class CleanupFailed:
    """The remote delete returned a nonzero status."""

    rc: int


@dataclass(frozen=True)
class CleanupSkipped:
    """The run selected another target directory."""


@dataclass(frozen=True)
class CleanupKept:
    """The mirror's build output was kept after the free-space check."""


@dataclass(frozen=True)
class CleanupUnconfirmed:
    """The remote command did not report a usable cleanup status."""


@dataclass(frozen=True)
class CleanupStreamTimedOut:
    """The SSH stream remained open past the cleanup deadline."""

    seconds: float

    def detail(self) -> str:
        return f"cleanup timed out after {self.seconds:g} s"


CleanupOutcome = (CleanupDone | CleanupRemovedWithoutFacts | CleanupFailed | CleanupSkipped | CleanupKept
                  | CleanupUnconfirmed | CleanupStreamTimedOut)


@dataclass(frozen=True)
class ReportedMacStatus:
    """The exit status reported by the remote command."""

    status: int
    cleanup: CleanupOutcome = CleanupUnconfirmed()
    build_target_directory: str = ""


@dataclass(frozen=True)
class MacNextestSetupFailed:
    """The remote command reported a nextest setup failure."""

    cleanup: CleanupOutcome = CleanupUnconfirmed()


@dataclass(frozen=True)
class ToolVersionMismatch:
    """The reason describes incompatible local and remote tool versions."""
    reason: str


@dataclass(frozen=True)
class MissingMacStatus:
    """The remote command ended without a usable exit status."""

    detail: str = 'runner sent no final status'
    cleanup: CleanupUnconfirmed | CleanupStreamTimedOut = CleanupUnconfirmed()


@dataclass(frozen=True)
class MalformedMacVerdict(MissingMacStatus):
    """The exact attempt key had an invalid verdict payload."""

    detail: str = "runner sent a malformed final status"


@dataclass(frozen=True)
class MacSshLocalError(MissingMacStatus):
    """A local SSH error prevented the runner from sending a verdict."""


def parse_mac_verdict(marker: str) -> ReportedMacStatus | MacNextestSetupFailed | MissingMacStatus:
    if marker == MAC_NEXTTEST_SETUP_FAILURE:
        return MacNextestSetupFailed()
    if match := re.fullmatch(r"mac_exit=([0-9]+)", marker):
        digits = match.group(1).lstrip("0") or "0"
        if len(digits) <= 3 and int(digits) <= 255:
            return ReportedMacStatus(int(digits))
    return MISSING_MAC_STATUS


def keyed_mac_verdict(line: str, channel: NativeMacVerdictChannel
                     ) -> ReportedMacStatus | MacNextestSetupFailed | MissingMacStatus:
    key = channel.prefix.removesuffix(" ")
    if not line.startswith(key):
        return MISSING_MAC_STATUS
    suffix = line[len(key):]
    if suffix and not suffix[0].isspace():
        return MISSING_MAC_STATUS
    if suffix.startswith(" ") and suffix.endswith("\n"):
        result = parse_mac_verdict(suffix[1:-1])
        if not isinstance(result, MissingMacStatus):
            return result
    return MalformedMacVerdict()


@dataclass(frozen=True)
class MacSshDisconnected:
    """SSH failed before the remote command sent a verdict."""

    observed_at: float
    observed_monotonic: float
    keepalive_expired: bool


class MacFenceState(StrEnum):
    RUNNING = "running"
    PREPARED = "prepared"
    MISSING = "missing"


@dataclass(frozen=True)
class MacAttemptSameBoot:
    """The Mac reports the exact start fence on the original boot."""

    fence: MacFenceState
    verdict: ReportedMacStatus | MacNextestSetupFailed | MissingMacStatus


@dataclass(frozen=True)
class MacAttemptRestarted:
    """The same Mac reports a different boot session UUID."""

    boot: claim_state.MacAttemptBoot
    verdict: ReportedMacStatus | MacNextestSetupFailed | MissingMacStatus
    observed_at: float


@dataclass(frozen=True)
class MacReconnectIdentityUnavailable:
    """The reply cannot confirm the Mac boot for this attempt."""

    no_reply: bool = False


@dataclass(frozen=True)
class MacReconnectProbeRefused(MacReconnectIdentityUnavailable):
    """The boot probe ended without proof of a restart."""

    detail: str = field(kw_only=True)

    @classmethod
    def from_ssh_exit(cls, reply: subprocess.CompletedProcess[bytes]) -> MacReconnectProbeRefused:
        """Report the SSH exit status in the diagnostic."""
        return cls(detail=f"SSH exited {reply.returncode} without restart proof")


@dataclass(frozen=True)
class MirrorBusyRefusal:
    """The launcher refused before starting the mirror command."""

    holder: KnownMacJob | RecordedMirrorSession | UnreadableMacHolder


def _mirror_process_holder(holder: MacHolder) -> bool:
    return (isinstance(holder, MirrorProcessHolder)
            or isinstance(holder, UnreadableMacHolder) and holder.mirror_check is MirrorBusyCheck.PROCESS)


@dataclass(frozen=True)
class NoMirrorBusyRefusal:
    """The launcher supplied no busy refusal."""


NO_MIRROR_BUSY_REFUSAL = NoMirrorBusyRefusal()


@dataclass(frozen=True)
class LegacyMirrorBusyRefusal:
    """A busy diagnostic gives no proof of who started or holds the work."""


@dataclass(frozen=True)
class UnresolvedSlotStartup:
    """The Linux slot refused startup because earlier ownership remains unresolved."""


@dataclass(frozen=True)
class CleanupAfterVerdict:
    """Start the cleanup deadline when the command sends its verdict."""

    seconds: float


@dataclass(frozen=True)
class CleanupOnly:
    """Start the cleanup deadline before starting SSH."""

    seconds: float


RemoteRunStatus = (ReportedMacStatus | MacNextestSetupFailed | MissingMacStatus
                   | UnresolvedSlotStartup | ToolVersionMismatch | MirrorBusyRefusal | LegacyMirrorBusyRefusal
                   | MacSshDisconnected)
MISSING_MAC_STATUS = MissingMacStatus()


@dataclass(frozen=True)
class UnavailableProbe:
    """A probe that did not return a complete availability snapshot."""

    detail: str = ""


ProbeResult = ProbeSnapshot | UnavailableProbe | UnresolvedSlotStartup
UNAVAILABLE_PROBE = UnavailableProbe()


@dataclass(frozen=True)
class ReachableHost:
    """The host completed a command over SSH."""


@dataclass(frozen=True)
class UnreachableHost:
    """The host could not complete the reachability probe."""

    reason: str


HostReachability = ReachableHost | UnreachableHost


@final
class OffloadInterrupted(Exception):
    """A signal that requires child cleanup and claim release."""

    def __init__(self, signal_number: int) -> None:
        super().__init__(signal_number)
        self.signal_number = signal_number


class CliArguments(argparse.Namespace):
    """Arguments accepted by the offload command."""

    def __init__(self) -> None:
        super().__init__()
        self.command: str = ""
        self.repo_root: str = ""
        self.source_root: str = ""
        self.package: str = ""
        self.call_id: str = ""
        self.run_id: str = ""
        self.filter_run: bool = False
        self.result: str | None = None
        self.settings: str = ""
        self.target: str = ""
        self.last_decline: str = ""
        self.copy: bool = False
        self.nextest_words: list[str] = []
        self.verb: MacVerb = "nextest"
        self.kind: str = ""
        self.claim_owner_pid: int = 0
        self.claim_id: str = ""
        self.episode: str = ""
        self.attempt: str = ""
        self.claim_session: str = ""
        self.assignment_file: str = ""
        self.environment: list[str] = []
        self.fetch: str | None = None


class CommandOutputStream(Protocol):
    def fileno(self) -> int: ...


class RunStream(StrEnum):
    RUNNER = "runner"
    SSH = "ssh"


def bounded_output_lines(output: CommandOutputStream, remaining: Callable[[], float | None],
                         ssh_errors: CommandOutputStream | None = None) -> Generator[tuple[RunStream, bytes]]:
    """Read complete lines without letting a partial line block the cleanup deadline."""
    streams = {output.fileno(): RunStream.RUNNER}
    if ssh_errors is not None:
        streams[ssh_errors.fileno()] = RunStream.SSH
    with selectors.PollSelector() as reader:
        yield from _read_output_lines(reader, streams, remaining)


def _read_output_lines(reader: selectors.PollSelector, streams: Mapping[int, RunStream],
                       remaining: Callable[[], float | None]) -> Generator[tuple[RunStream, bytes]]:
    """Read lines while the caller owns selector cleanup."""
    tails = {fd: bytearray() for fd in streams}
    for fd in streams:
        _ = reader.register(fd, selectors.EVENT_READ)
    while reader.get_map():
        timeout = remaining()
        if timeout is not None and timeout <= 0:
            raise TimeoutError
        ready = reader.select(timeout)
        if not ready:
            raise TimeoutError
        for key, _events in ready:
            fd = key.fd
            chunk = os.read(fd, 65536)
            tail = tails[fd]
            if not chunk:
                if tail:
                    yield streams[fd], bytes(tail)
                _ = reader.unregister(fd)
                continue
            *lines, last = chunk.split(b"\n")
            if not lines:
                tail.extend(last)
                continue
            tail.extend(lines[0])
            yield streams[fd], bytes(tail) + b"\n"
            for line in lines[1:]:
                yield streams[fd], line + b"\n"
            tails[fd] = bytearray(last)


class FixedOffloadClearance(Enum):
    """Track fixed folder clearance and a confirmed launch refusal."""

    PENDING = "the holder must keep the folder"
    PERMITTED = "the holder can clear the folder"
    LAUNCH_REFUSED = "the holder can check clearance after a confirmed launch refusal"
    CONFIRMED = "the holder confirmed clearance"
    RETAINED_AFTER_LAUNCH_REFUSAL = "the holder exited after a confirmed launch refusal and kept the folder"


class CaptureStopped(RuntimeError):
    """The owner stopped the background command."""


class CaptureLaunchGate:
    """Allow controllers to share one boundary for process launch."""

    def __init__(self) -> None:
        self.closed: Event = Event()
        self._lock: Lock = Lock()

    @contextmanager
    def starting(self) -> Generator[None]:
        with self._lock:
            if self.closed.is_set():
                raise CaptureStopped("The service is closing.")
            yield

    def close(self) -> None:
        with self._lock:
            self.closed.set()


_CAPTURE_OWNER: ContextVar[ProcessController | None] = ContextVar("offload_capture_owner", default=None)


class FloorLockMode(Enum):
    WAIT = "wait"
    RETURN_SHORT = "return short"


class RsyncStallLimit(Enum):
    CONFIGURED = "configured"
    UNLIMITED = "unlimited"


def run_probe_ssh(arguments: Sequence[str], timeout: float, environment: Mapping[str, str] | None = None,
                  *, errors: str = "strict") -> subprocess.CompletedProcess[str]:
    """Use the background controller when a worker owns this SSH command."""
    controller = _CAPTURE_OWNER.get()
    if controller is None:
        return subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout, check=False, env=environment, errors=errors)
    reply = controller.capture(arguments, CommandTimeLimit(timeout), stdin=subprocess.DEVNULL,
                               environment=environment, errors=errors)
    if isinstance(reply, CommandTimedOut):
        raise subprocess.TimeoutExpired(arguments, timeout)
    if isinstance(reply, CommandCouldNotStart):
        raise OSError("The SSH probe could not start.")
    return subprocess.CompletedProcess(arguments, reply.status, reply.stdout, reply.stderr)


class ProcessController:
    """Starts one child at a time and exposes it to signal cleanup."""

    def __init__(self, *, floor_lock_mode: FloorLockMode = FloorLockMode.WAIT,
                 launch_gate: CaptureLaunchGate | None = None,
                 rsync_stall_limit: RsyncStallLimit = RsyncStallLimit.CONFIGURED) -> None:
        self.active: ActiveProcess = IDLE_PROCESS
        self.fixed_clearance: FixedOffloadClearance = FixedOffloadClearance.PENDING
        self.floor_lock_mode: FloorLockMode = floor_lock_mode
        self.rsync_stall_limit: RsyncStallLimit = rsync_stall_limit
        self._capture_lock: Lock = Lock()
        self._capture_closed: bool = False
        self._launch_gate: CaptureLaunchGate | None = launch_gate
        self.attempt_evidence: AttemptEvidence = AttemptEvidence()
        self.copy_failure_detail: str = ""
        self.copy_link_interrupted: bool = False
        self.copy_refusal: MirrorBusyRefusal | NoMirrorBusyRefusal = NoMirrorBusyRefusal()
        self.mirror_launch_refusal_key: str = ""
        self.mirror_launch_refusal: MirrorBusyRefusal | LegacyMirrorBusyRefusal | NoMirrorBusyRefusal = NoMirrorBusyRefusal()
        self.placement: DirectOffloadRequest | AssignedOffloadRequest = DirectOffloadRequest()
        self.pending: SettledDispatchOperations | PendingClaimOperation | PendingStartOperation | AcknowledgedStartOperation | PendingHanaOperation = SettledDispatchOperations()
        self.hana_output: HanaCommandOutput = HanaCommandOutput()
        self.hana_record_writes: list[OffloadRecordWrite] = []
        self.hana_settlement: hana_execution.HanaSettled | NoHanaSettlement = NoHanaSettlement()
        self.expected_claim: claim_state.ClaimIdentity | claim_state.NoClaimIdentity = claim_state.NO_CLAIM_IDENTITY
        self.claim_identity: claim_state.ClaimIdentity | claim_state.NoClaimIdentity = claim_state.NO_CLAIM_IDENTITY
        self.claim_settings: Path | DefaultMacSettings = eligibility.DEFAULT_MAC_SETTINGS
        self.claim_target: str = ""
        self.claim_scope_key: str = "run"
        self.mac_repository: claim_state.SavedMacRepository = claim_state.NO_SAVED_MAC_REPOSITORY
        self.mac_attempt_boot: claim_state.MacAttemptBoot | claim_state.MacAttemptBootUnavailable = (
            claim_state.MacAttemptBootUnavailable())
        self.mac_restart: MacAttemptRestarted | MacRestartNotConfirmed = claim_state.MAC_RESTART_NOT_CONFIRMED
        self.mac_verdict_probe_refused: bool = False
        self.native_verdict: NativeMacVerdictChannel | None = None

    @contextmanager
    def own_captures(self) -> Generator[None]:
        """Own commands started by the current background operation."""
        token = _CAPTURE_OWNER.set(self)
        try:
            yield
        finally:
            _CAPTURE_OWNER.reset(token)

    def close_captures(self) -> None:
        """Stop the active group and prevent another command from starting."""
        with self._capture_lock:
            self._capture_closed = True
            if isinstance(self.active, RunningProcessGroup):
                process_group.stop_process_group(self.active.process)

    def stop(self) -> None:
        active = self.active
        if isinstance(active, LocalClaimAttempt):
            return
        if not isinstance(active, RunningProcess):
            return
        process = active.process
        if isinstance(active, RunningProcessGroup):
            active.kill()
            _ = process.wait()
        elif process.poll() is None:
            process.terminate()
            try:
                _ = process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                _ = process.wait()
        self.active = IDLE_PROCESS
        if not isinstance(self.pending, (PendingStartOperation, PendingHanaOperation)):
            self.pending = SettledDispatchOperations()

    def defer_claim_interrupt(self, signal_number: int) -> bool:
        if not isinstance(self.active, LocalClaimAttempt):
            return False
        self.active.interruption = OffloadInterrupted(signal_number)
        return True

    def complete_claim(self, arguments: Sequence[str], attempt: LocalClaimAttempt) -> None:
        """Read the bounded local claim's reply even when the runner is signalled."""
        self.active = attempt
        self.pending = PendingClaimOperation()
        try:
            try:
                process = subprocess.Popen(
                    arguments,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
            except OSError:
                self.attempt_evidence.provider = placement.NoProviderClaim()
                attempt.answer = read_claim_answer(COMMAND_COULD_NOT_START)
            else:
                attempt.process = RunningProcess(process)
                stdout, stderr = process.communicate()
                answer = CommandOutput(process.returncode, stdout, stderr)
                expected = self.expected_claim
                attempt.answer = read_claim_answer(answer, expected=expected,
                    assigned_slot=self.placement.assignment.destination.slot
                        if isinstance(self.placement, AssignedOffloadRequest) else 0)
                if not self.accept_claim_reply(answer) and answer.status not in (
                        10, 11, 12, claim_state.LEGACY_WAIT_CLAIM_RELEASED):
                    self.inspect_claim(attempt, expected)
        finally:
            if isinstance(attempt.process, RunningProcess) and attempt.process.process.poll() is None:
                process = attempt.process.process
                process.terminate()
                try:
                    _ = process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    _ = process.wait()
            self.active = IDLE_PROCESS
            self.pending = SettledDispatchOperations()

    def accept_claim_reply(self, answer: CommandOutput) -> bool:
        """Keep the identity, fence and Mac repository of a granted claim reply."""
        identity = claim_state.reply_claim_identity(answer.stdout)
        if answer.status not in (0, 13) or not isinstance(identity, claim_state.ClaimIdentity):
            return False
        self.claim_identity = identity
        for line in answer.stdout.splitlines():
            if line.startswith("claim_fence="):
                self.claim_scope_key = line.removeprefix("claim_fence=")
            if line.startswith("mac_repository="):
                self.mac_repository = claim_state.mac_repository_record(
                    cast(object, json.loads(line.removeprefix("mac_repository="))))
                self.claim_scope_key = self.mac_repository.fence_scope_key()
        return True

    def inspect_claim(self, attempt: LocalClaimAttempt,
                      expected: claim_state.ClaimIdentity | claim_state.NoClaimIdentity) -> None:
        """Inspect an uncertain response without another acquisition."""
        if not isinstance(self.placement, AssignedOffloadRequest) or not isinstance(expected, claim_state.ClaimIdentity):
            return
        assigned = self.placement.assignment
        paths = claim_state.state_paths(assigned.destination.target)
        with claim_state.locked(paths.lock):
            claims, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))
            for held in claims:
                record = held.record
                if "remote_host" not in record or "replaced_reservation" in record:
                    continue
                identity = claim_state.claim_identity(record)
                cleanup = record.get("cleanup_pending") is True
                if identity != expected and not (cleanup and record.get("cleanup_request_id") == expected.claim_id):
                    continue
                scope = assigned.destination.scope
                matches = (held.matches_mac_assignment_scope(scope) if paths.platform == "macos" else held.scope == scope)
                if paths.platform == "macos" and cleanup and not record.get("repo_key"):
                    matches = True
                if (not matches or record["pid"] != os.getpid()
                        or record["submitting_session"] != claim_state.session_id(assigned.session)):
                    continue
                start = process_identity.process_start(os.getpid())
                if not isinstance(start, process_identity.Started) or start.start != record["proc_start"]:
                    continue
                if (paths.platform == "macos" and not cleanup
                        and claim_state.claim_pending_start(paths, held.path, record).exists()):
                    continue
                self.claim_identity = identity
                self.claim_scope_key = claim_state.claim_fence_scope_key(held.path, record)
                self.mac_repository = claim_state.saved_mac_repository(record)
                _, slot = claim_state.legacy_linux_claim_name(held.path)
                if cleanup:
                    attempt.answer = TakenOverMacClaim(record["remote_host"], slot)
                else:
                    attempt.answer = FreshMacClaim(slot)
                return

    def capture(
        self,
        arguments: Sequence[str],
        deadline: CommandDeadline = NO_COMMAND_TIME_LIMIT,
        *,
        stdin: int | None = None,
        environment: Mapping[str, str] | None = None,
        errors: str = "strict",
        pass_fds: tuple[int, ...] = (),
        directory_fd: int | None = None,
    ) -> CapturedCommandResult:
        """Run one child and capture its output.

        Known limit: a signal inside subprocess.Popen, or before its handle is assigned, can leave
        the child running. A second signal while the launch guard reaps the child can do the same.
        """
        if arguments[0] == "rsync":
            stall_option: tuple[str, ...] = ()
            if self.rsync_stall_limit is RsyncStallLimit.CONFIGURED:
                stall_seconds = conf.read("build_targets").whole(STALL_TIMEOUT_KEY)
                stall_option = (f"--timeout={stall_seconds}",)
            arguments = [*arguments[:2], "--stats", *arguments[2:-2], *stall_option, *arguments[-2:]]
        if directory_fd is not None:
            launcher = "import os, sys; os.fchdir(int(sys.argv[1])); os.execvp(sys.argv[2], sys.argv[2:])"
            arguments = [sys.executable, "-I", "-S", "-c", launcher, str(directory_fd), *arguments]
            pass_fds = (*pass_fds, directory_fd)
        if isinstance(deadline, ClaimReleaseDeadline) and deadline.remaining() <= 0:
            return COMMAND_TIMED_OUT
        background = _CAPTURE_OWNER.get()
        owner = background if background is not None else self
        group = background is not None or isinstance(deadline, ClaimReleaseDeadline)
        with owner._capture_lock, owner._launch_gate.starting() if owner._launch_gate is not None else nullcontext():
            if owner._capture_closed:
                raise CaptureStopped
            process: subprocess.Popen[bytes] | None = None
            try:
                with build_folders.child_publication_descriptors((), pass_fds) as descriptors:
                    process = subprocess.Popen(
                        arguments,
                        stdin=stdin,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        start_new_session=group,
                        env=environment,
                        pass_fds=descriptors,
                    )
                active = RunningProcessGroup(process) if group else RunningProcess(process)
                owner.active = active
            except BaseException as error:
                if process is None:
                    if isinstance(error, OSError):
                        return COMMAND_COULD_NOT_START
                    raise
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        if group:
                            process_group.send_process_group(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    _ = process.wait()
                owner.active = IDLE_PROCESS
                raise
        try:
            try:
                timeout = (deadline.remaining() if isinstance(deadline, ClaimReleaseDeadline)
                           else deadline.seconds if isinstance(deadline, CommandTimeLimit) else None)
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                active.kill()
                # A descendant may still hold a pipe open after the command ends.
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
                _ = process.wait()
                self.observe_command(arguments, error.stdout or b"", error.stderr or b"")
                if arguments[0] in ("ssh", "rsync"):
                    self.attempt_evidence.traffic.transfers[-1]["complete"] = False
                return COMMAND_TIMED_OUT
            self.observe_command(arguments, stdout, stderr)
            return CommandOutput(process.returncode, stdout.decode(errors=errors), stderr.decode(errors=errors))
        finally:
            with owner._capture_lock:
                owner.active = IDLE_PROCESS
                if owner._capture_closed:
                    raise CaptureStopped

    def observe_command(self, arguments: Sequence[str], stdout: bytes, stderr: bytes) -> None:
        if arguments[0] not in ("ssh", "rsync"):
            return
        if arguments[0] == "ssh":
            operation = "ssh_control"
        elif any(word.startswith("--files-from=") for word in arguments):
            operation = "rsync_scripts"
        elif ":" in arguments[-2]:
            operation = "rsync_fetch"
        else:
            operation = "rsync_source"
        self.attempt_evidence.traffic.observe_bytes(operation, list(arguments), stdout, stderr)

    def capture_copy(
        self, arguments: Sequence[str], deadline: CommandDeadline = NO_COMMAND_TIME_LIMIT,
    ) -> CapturedCommandResult:
        """Keep command errors for the copy refusal."""
        result = self.capture(arguments, deadline)
        if isinstance(result, CommandOutput):
            if result.status != 0 and result.stderr.strip():
                error = "; ".join(line for line in result.stderr.strip().splitlines()
                                  if not line.startswith(floor_claims.MIRROR_REFUSAL_RESULT))
                if error:
                    self.copy_failure_detail = f"copy: {arguments[0]}: {error}"
        else:
            error = "timed out" if isinstance(result, CommandTimedOut) else "could not start"
            self.copy_failure_detail = f"copy: {arguments[0]}: {error}"
        return result

    def stream_mac_run(
        self, arguments: Sequence[str],
        cleanup_limit: CleanupAfterVerdict | CleanupOnly | NoCommandTimeLimit = NO_COMMAND_TIME_LIMIT,
    ) -> RemoteRunStatus:
        deadline = time.monotonic() + cleanup_limit.seconds if isinstance(cleanup_limit, CleanupOnly) else math.inf

        def remaining() -> float | None:
            return None if deadline == math.inf else max(0.0, deadline - time.monotonic())

        self.pending = PendingStartOperation()
        uses_ssh = arguments[0] == "ssh"
        try:
            process = subprocess.Popen(
                arguments,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if uses_ssh else subprocess.STDOUT,
            )
        except OSError as error:
            self.pending = SettledDispatchOperations()
            return (MacSshLocalError(f"could not start the runner: {error}")
                    if self.native_verdict is not None else MISSING_MAC_STATUS)
        self.attempt_evidence.execution = execution_identity.ExecutionEvidenceUnavailable(
            "the remote start has no final observation", time.time())
        raw_output = process.stdout
        if raw_output is None:
            process.kill()
            _ = process.wait()
            return MISSING_MAC_STATUS
        output = cast(BinaryIO | TextIO, raw_output)
        self.active = RunningProcess(process)
        status: RemoteRunStatus = MISSING_MAC_STATUS
        cleanup: CleanupOutcome = CleanupUnconfirmed()
        held_status_line = ""
        mismatch = ""
        self.mirror_launch_refusal = NoMirrorBusyRefusal()
        build_target_directory = ""
        received_bytes = 0
        finished_output = False
        exit_status = 0
        disconnect: MacSshDisconnected | None = None
        ssh_local_error = ""
        malformed_verdict = False
        channel = self.native_verdict
        try:
            ssh_errors = cast(BinaryIO | TextIO | None, process.stderr) if uses_ssh else None
            lines = (bounded_output_lines(output, remaining, ssh_errors)
                     if uses_ssh or not isinstance(cleanup_limit, NoCommandTimeLimit)
                     else ((RunStream.RUNNER, line) for line in output))
            for origin, raw_line in lines:
                if isinstance(raw_line, bytes):
                    received_bytes += len(raw_line)
                    line = raw_line.decode("utf-8", errors="replace")
                else:
                    received_bytes += len(raw_line.encode("utf-8"))
                    line = raw_line
                line = line.replace("\r\n", "\n")
                marker = line[:-1] if line.endswith("\n") else ""
                if marker.startswith("mac_trim="):
                    print(line, end="", flush=True)
                    continue
                if origin is RunStream.SSH:
                    diagnostic = line.removesuffix("\n")
                    if disconnect is None and eligibility.ssh_transport_failed(diagnostic):
                        disconnect = MacSshDisconnected(
                            time.time(), time.monotonic(), eligibility.ssh_keepalive_expired(diagnostic))
                    if not ssh_local_error and eligibility.ssh_local_error(diagnostic):
                        ssh_local_error = diagnostic
                    print(line, end="", flush=True)
                    continue
                identity = self.claim_identity
                if (isinstance(identity, claim_state.ClaimIdentity)
                        and marker == "dispatch_start_settled=" + pending_start_key(identity)):
                    self.pending = SettledDispatchOperations()
                    if isinstance(offload_fixed_folder.get(), NoFixedOffloadFolder):
                        forget_settled_start(pending_start_path(self.claim_target, identity, scope_key=self.claim_scope_key))
                    if not isinstance(status, ReportedMacStatus):
                        self.attempt_evidence.execution = execution_identity.ExecutionNotStarted()
                    continue
                if (isinstance(identity, claim_state.ClaimIdentity)
                        and marker == "dispatch_start_pending=" + pending_start_key(identity)):
                    self.pending = PendingStartOperation()
                    continue
                refusal = mirror_busy_refusal(marker, self.mirror_launch_refusal_key)
                if isinstance(refusal, MirrorBusyRefusal):
                    self.mirror_launch_refusal = refusal
                    continue
                if isinstance(self.mirror_launch_refusal, NoMirrorBusyRefusal) and legacy_mirror_busy_line(marker):
                    self.mirror_launch_refusal = LegacyMirrorBusyRefusal()
                if marker.startswith("build_target_directory="):
                    build_target_directory = marker.removeprefix("build_target_directory=")
                    continue
                if re.match(r"[A-Za-z0-9_-]+ version mismatch: ", marker):
                    mismatch = marker
                    print(line, end="", flush=True)
                    continue
                if marker == "linux_startup=unresolved":
                    if self.native_verdict is None or not isinstance(status, (ReportedMacStatus, MacNextestSetupFailed)):
                        status = UnresolvedSlotStartup()
                        held_status_line = ""
                        cleanup = CleanupUnconfirmed()
                    continue
                if channel is not None and line == held_status_line:
                    continue
                if channel is None:
                    # Only a valid legacy exit status can end at EOF.
                    legacy_status = line.removesuffix("\n") if line.startswith("mac_exit=") else marker
                    verdict = parse_mac_verdict(legacy_status)
                else:
                    verdict = keyed_mac_verdict(line, channel)
                invalid_legacy_status = (channel is None and isinstance(verdict, MissingMacStatus)
                                         and re.fullmatch(r"mac_exit=[0-9]+", marker) is not None)
                if (isinstance(verdict, MalformedMacVerdict)
                        or channel is None and marker.startswith("mac_exit=") and isinstance(verdict, MissingMacStatus)):
                    malformed_verdict = True
                if not isinstance(verdict, MissingMacStatus) or invalid_legacy_status:
                    if held_status_line:
                        print(held_status_line, end="", flush=True)
                    status = verdict
                    if isinstance(status, (ReportedMacStatus, MacNextestSetupFailed)):
                        self.pending = AcknowledgedStartOperation()
                        held_status_line = line if channel is None else line.removeprefix(channel.prefix)
                        if isinstance(cleanup_limit, CleanupAfterVerdict) and deadline == math.inf:
                            deadline = time.monotonic() + cleanup_limit.seconds
                    else:
                        held_status_line = ""
                        print(line, end="", flush=True)
                    cleanup = CleanupUnconfirmed()
                    continue
                if marker.startswith("mac_cleanup="):
                    cleanup = parse_cleanup(marker.removeprefix("mac_cleanup="))
                    continue
                if held_status_line:
                    print(held_status_line, end="", flush=True)
                    held_status_line = ""
                if channel is None or not isinstance(status, (ReportedMacStatus, MacNextestSetupFailed)):
                    status = MISSING_MAC_STATUS
                    cleanup = CleanupUnconfirmed()
                print(line, end="", flush=True)
            timeout = remaining()
            exit_status = process.wait() if timeout is None else process.wait(timeout=timeout)
            finished_output = True
        except (TimeoutError, subprocess.TimeoutExpired):
            if isinstance(cleanup_limit, NoCommandTimeLimit):
                raise
            with suppress(ProcessLookupError):
                process.kill()
            _ = process.wait()
            cleanup = CleanupStreamTimedOut(cleanup_limit.seconds)
        finally:
            if process.poll() is None:
                self.stop()
            self.active = IDLE_PROCESS
            startup_refused = isinstance(status, UnresolvedSlotStartup)
            if isinstance(self.pending, AcknowledgedStartOperation) or mismatch or startup_refused:
                self.pending = SettledDispatchOperations()
            if (mismatch or startup_refused) and not isinstance(status, ReportedMacStatus):
                self.attempt_evidence.execution = execution_identity.ExecutionNotStarted()
            output.close()
            if uses_ssh and process.stderr is not None:
                process.stderr.close()
            if uses_ssh:
                self.attempt_evidence.traffic.transfers.append({"operation": "ssh_run",
                    "sent_bytes": len(arguments[-1].encode("utf-8")),
                    "received_bytes": received_bytes, "complete": finished_output})
        if isinstance(status, ReportedMacStatus):
            return ReportedMacStatus(status.status, cleanup, build_target_directory)
        if isinstance(status, MacNextestSetupFailed):
            return MacNextestSetupFailed(cleanup)
        if channel is not None and malformed_verdict:
            return MalformedMacVerdict()
        if channel is not None and ssh_local_error:
            return MacSshLocalError(ssh_local_error)
        if isinstance(cleanup, CleanupStreamTimedOut):
            return MissingMacStatus(cleanup.detail(), cleanup)
        if mismatch:
            return ToolVersionMismatch(mismatch)
        if isinstance(status, UnresolvedSlotStartup):
            return status
        if (exit_status == 255 and disconnect is not None
                and not (malformed_verdict or ssh_local_error)):
            return disconnect
        if finished_output and exit_status != 255:
            refusal = self.mirror_launch_refusal
            if isinstance(refusal, MirrorBusyRefusal) and exit_status == copy_record.COPY_ERROR_STATUS:
                return refusal
            if isinstance(refusal, LegacyMirrorBusyRefusal):
                return refusal
        return MissingMacStatus(f"runner exited with status {exit_status} without a final status")

    def keep_mirror_observation(self) -> None:
        """Record the restriction before a mirror copy or launch."""
        if isinstance(identity := self.claim_identity, claim_state.ClaimIdentity):
            path = pending_start_path(self.claim_target, identity, scope_key=self.claim_scope_key)
            write_text_atomic(path, MIRROR_OBSERVATION_ONLY)


def parse_cleanup(value: str) -> CleanupOutcome:
    removed = re.fullmatch(r"0 ([0-9]+|-) ([0-9]+(?:[.][0-9]+)?)", value)
    if removed:
        size = CleanupSizeNotMeasured() if removed[1] == "-" else MeasuredCleanupSize(int(removed[1]))
        return CleanupDone(size, float(removed[2]))
    if value == "skipped":
        return CleanupSkipped()
    if value == "kept":
        return CleanupKept()
    if not re.fullmatch(r"[0-9]+", value):
        return CleanupUnconfirmed()
    digits = value.lstrip("0") or "0"
    if len(digits) > 3:
        return CleanupUnconfirmed()
    rc = int(digits)
    if rc == 0:
        return CleanupRemovedWithoutFacts()
    return CleanupFailed(rc) if 0 < rc <= 255 else CleanupUnconfirmed()


def report_cleanup(cleanup: CleanupOutcome, target: str, *, path: str, free_floor_gib: float) -> None:
    label = target or "Mac"
    if isinstance(cleanup, CleanupDone):
        size = gib(cleanup.size.kib * 1024) if isinstance(cleanup.size, MeasuredCleanupSize) else "size not measured"
        print(f"{label} build output removed: {path}, {size}; "
              + f"Mac free {cleanup.free_gib:g} GiB under the {free_floor_gib:g} GiB floor", flush=True)
    elif isinstance(cleanup, CleanupFailed):
        print(f"{label} build output not removed: {cleanup.rc}", flush=True)
    elif isinstance(cleanup, CleanupSkipped):
        print(f"{label} build output kept: the run used another target dir", flush=True)
    elif isinstance(cleanup, CleanupUnconfirmed):
        print(f"{label} build output cleanup unconfirmed", flush=True)
    elif isinstance(cleanup, CleanupStreamTimedOut):
        print(f"{label} build output {cleanup.detail()}", flush=True)


def result_destination(path: str | None) -> ResultDestination:
    return ResultFile(Path(path)) if path is not None else NO_RESULT_FILE


def elapsed_seconds(started: float) -> float:
    return max(0.0, time.monotonic() - started)


def declined(reason: NonBusyMacDeclineReason, started: float) -> DeclinedMacRun:
    return DeclinedMacRun(reason, elapsed_seconds(started))


def decline_already_shown(reason: MacDeclineReason, last_decline: LastMacDecline) -> bool:
    return isinstance(last_decline, PriorMacDecline) and reason == last_decline.reason


def fetch_result(result: MacOffloadResult) -> FetchResult:
    return result.fetch if isinstance(result, (PassedOnMac, FailedOnMac, NoTestMatchedOnMac)) else FetchNotRun()


def write_result(
    result: MacOffloadResult,
    destination: ResultDestination,
    last_decline: LastMacDecline = NO_PRIOR_MAC_DECLINE,
    verb: MacVerb = "nextest",
    target: str = "",
    evidence: AttemptEvidence | None = None,
    fetch: FetchFolder | NoFetch = NO_FETCH,
) -> int:
    """Write the wire form and return the exit status for one outcome."""
    label = target or "Mac"
    linux = (isinstance(destination, ResultFile) and bool(target)
             and not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target).platform))
    if isinstance(result, (PassedOnMac, PassedOnTarget)):
        mac = "passed"
        reason = ""
        status = 0
    elif isinstance(result, NoTestMatchedOnMac):
        mac = "declined"
        reason = "no_tests"
        status = 75
        print(f"mac_test: no test matched on the {label}; running on natedev instead")
    elif isinstance(result, (FailedOnMac, FailedOnTarget)):
        mac = "failed"
        reason = ""
        status = result.status
        advice = (
            "only a test that must run on Linux may rerun with --local to run it on natedev."
            if verb == "nextest" else "fix the finding in the local worktree; the mirror sends no edits back."
        )
        if verb == "mend-fix":
            print("mac_test: the Mac fix pass did not pass; natedev repairs the tree")
        elif target:
            print(f"mac_test: this ran on {label}. Treat the failure as real. Fix it in the local worktree.")
        else:
            print("mac_test: this ran on the Mac (macOS). Treat the failure as real and fix it; " + advice)
    elif isinstance(result, HanaCommandAdmissionRefused):
        mac = "hana_command_admission_refused"
        reason = result.reason
        status = 75
        if not isinstance(destination, ResultFile) or os.environ.get('BUILDLOG_PINNED_TARGET') != target:
            from scripts.build_queue.admission_client import first_hana_image_notice

            if reason != placement.HANA_IMAGE_STALE or first_hana_image_notice():
                print(f"mac_test: The Hana command did not start on {label}. {reason}")
    elif isinstance(result, LostMacRun):
        mac = "lost"
        reason = result.detail if target else ""
        status = 75
        if isinstance(result, MacRunRestarted):
            reason = "mac_restarted"
            print("mac_test: the Mac restarted before the attempt gave a verdict")
        elif (isinstance(destination, ResultFile) and not linux
                and (isinstance(result, MacCleanupUnconfirmed)
                     or evidence is not None and evidence.launch_authorized and evidence.cleanup == "unconfirmed")):
            reason = "cleanup_unconfirmed"
            print(f"mac_test: the {label} {result.detail}. Cleanup remains unconfirmed.")
        elif (not isinstance(result, HanaGuestEndedRun) or not isinstance(destination, ResultFile)
                or os.environ.get('BUILDLOG_PINNED_TARGET') != target):
            print(f"mac_test: the {label} {result.detail}; local fallback requires admission")
    elif isinstance(result, DeclinedMacRun) and result.reason == claim_state.MAC_HISTORY_KEY_UNAVAILABLE:
        mac = "prelaunch_failed"
        reason = result.reason
        status = claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS
        print(f"mac_test: {reason} (the checkout has no readable history key)", file=sys.stderr)
    else:
        mac = "declined"
        reason = result.detail if isinstance(result, DeclinedMacRun) and result.detail else result.reason
        status = 75
        description = reason
        if isinstance(result, WaitClaimAdoptionDeclined):
            description = result.diagnostic
        elif isinstance(result, DeclinedMacRun) and result.reason == "disk":
            reason = "disk"
            description = f"disk: {result.detail}" if result.detail else reason
        elif isinstance(result, MacFolderStateRefusal) or (
                isinstance(result, DeclinedMacRun) and result.reason in ("source_changed", "runner", "unreachable")):
            reason = result.reason
        if not decline_already_shown(result.reason, last_decline):
            print(f"mac_test: not running on the {label} ({description})",
                  file=sys.stderr if isinstance(result, MacFolderStateRefusal) else sys.stdout)
    fixed = result.fix if isinstance(result, PassedOnMac) else FIX_NOT_RUN
    if isinstance(destination, ResultFile):
        holder_line = ""
        if isinstance(result, BusyMacDecline):
            holder_line = f"holder={holder_value(result.holder)}\n"
        prefix = f"outcome={mac}\ntarget={target}" if linux else f"mac={mac}"
        details = ""
        if linux:
            evidence = evidence or AttemptEvidence(evidence_at=time.time())
            count = str(evidence.unresolved_count) if isinstance(evidence.unresolved_count, int) else "unavailable"
            details = (f"slot={evidence.slot}\ncompletion={evidence.completion}\ncleanup={evidence.cleanup}\n"
                       + f"unresolved_count={count}\nevidence_at={evidence.evidence_at}\n")
        if isinstance(result, MacRunOutage):
            details += f"outage=MAC_STATUS_MISSING\noutage_since={result.outage_since}\n"
        if isinstance(result, (PassedOnMac, PassedOnTarget)) and result.build_target_directory:
            details += f'build_target_directory={result.build_target_directory}\n'
        _ = destination.path.write_text(
            f"{prefix}\nreason={reason}\nseconds={result.seconds:.6f}\n" + holder_line + details
            + (f"fetch={fetch_word(fetch_result(result))}\n" if isinstance(fetch, FetchFolder) else "")
            + (f"fix={fix_return.fix_word(fixed)}\n" if verb == "mend-fix" else ""),
            encoding="utf-8",
        )
    return status


def write_mirror_busy(config: OffloadConfig, repository: str, target: str) -> None:
    path = eligibility.mirror_busy_path(repository, target)
    with build_folders.hold_path_changes((path,)):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, f"{time.time() + config.mirror_busy_backoff_s:.6f}\n")


def mirror_busy_refusal(line: str, key: str) -> MirrorBusyRefusal | NoMirrorBusyRefusal:
    """Read the launcher result for this command."""
    prefix = f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} "
    if not key or not line.startswith(prefix):
        return NoMirrorBusyRefusal()
    try:
        value = cast(object, json.loads(line[len(prefix):]))
    except (ValueError, RecursionError):
        return NoMirrorBusyRefusal()
    match value:
        case {"check": "mirror process check", "processes": str(processes)}:
            detail = display_field(processes)
            return MirrorBusyRefusal(MirrorProcessHolder(detail) if detail
                                     else UnreadableMacHolder(MirrorBusyCheck.PROCESS))
        case {"session": str(session), "what": str(what)}:
            session = floor_claims.claim_display_field(session)
            if session:
                return MirrorBusyRefusal(KnownMacJob(f"session {session} ({floor_claims.claim_display_field(what)})"))
            return MirrorBusyRefusal(UnreadableMacHolder())
        case {"session": str(session)}:
            fields = cast(dict[str, object], value)
            check = next((item for item in MirrorBusyCheck if item.value == fields.get("check")),
                         MirrorBusyCheck.UNREPORTED)
            session = floor_claims.claim_display_field(session)
            if check is not MirrorBusyCheck.PROCESS and session and session != "unreadable":
                return MirrorBusyRefusal(RecordedMirrorSession(session, check))
            return MirrorBusyRefusal(UnreadableMacHolder(check))
        case _:
            return NoMirrorBusyRefusal()


def legacy_mirror_busy_line(line: str) -> bool:
    """Recognize a busy diagnostic without reading its holder."""
    return re.match(r"copies: [^\r\n]+?: busy; held by ", line) is not None


PROBE_RESULT_LOCK_NAME = "probe-result.lock"


def write_backoff(until: float, target: str = "mac", *, wait: bool = True, strict: bool = False) -> None:
    """Write the backoff record. A strict write reports file errors."""
    path = eligibility.backoff_path(target)
    try:
        with claim_state.locked(path.parent / PROBE_RESULT_LOCK_NAME, wait=wait):
            write_text_atomic(path, f"{until:.6f}\n", new_file_mode=0o600)
    except OSError:
        if strict:
            raise


ssh_options = eligibility.ssh_options


def ssh_prefix(config: OffloadConfig | eligibility.SshProbeSettings) -> list[str]:
    return ["ssh", *ssh_options(config), config.host]


def linux_mirror_root() -> Path:
    return Path('.local/state/build-target/mirror')


offload_mirror_root: ContextVar[MacMirrorRoot | None] = ContextVar("offload_mirror_root", default=None)
@dataclass(frozen=True)
class HeldOffloadFolder:
    """The active SSH holder protects this checkout."""
    path: Path


@dataclass(frozen=True)
class SavedOffloadFolder:
    """This remote record names the checkout of an earlier attempt."""
    path: Path


@dataclass(frozen=True)
class NoFixedOffloadFolder:
    pass


NO_FIXED_OFFLOAD_FOLDER = NoFixedOffloadFolder()
offload_fixed_folder: ContextVar[HeldOffloadFolder | NoFixedOffloadFolder] = ContextVar(
    "offload_fixed_folder", default=NO_FIXED_OFFLOAD_FOLDER)


def mac_mirror_root() -> MacMirrorRoot:
    """Read the remote mirror root without expanding the local home folder."""
    root = offload_mirror_root.get()
    return root if root is not None else conf.read("mac_test").value("mirror_root", MacMirrorRoot.parse)


def remote_mirror(repository: KnownRepository, target: str = "mac", slot: int = 1) -> str:
    if isinstance(fixed := offload_fixed_folder.get(), HeldOffloadFolder):
        return str(fixed.path)
    if target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform):
        raise ValueError("a Mac source checkout needs a fixed folder holder")
    if slot < 1:
        raise ValueError("slot must be positive")
    name = build_folders.repository_key_for(repository.policy_name, repository.key or repository.name)
    return str(build_folders.build_folder_path(build_folders.BuildFolderSpec(
        kind="mirror", parent=linux_mirror_root(), repository=name, owner=target, number=slot, suffix_length=0)))


def mirror_target(repository: KnownRepository, target: str, slot: int) -> str:
    return f"{remote_mirror(repository, target, slot)}/target"


def remote_home_path(path: str) -> str:
    """Quote an absolute path or a path below the remote home."""
    return shlex.quote(path) if Path(path).is_absolute() else '"$HOME"/' + shlex.quote(path)


def fixed_folder_record(identity: claim_state.ClaimIdentity, target: str, scope_key: str) -> SavedOffloadFolder:
    """Name the remote record for the attempt's leased folder."""
    return SavedOffloadFolder(start_fence_relative(identity, target, scope_key=scope_key).with_suffix(".folder"))


def reports_held_build_folder(line: bytes) -> bool:
    """Check for a complete refusal from the folder holder."""
    prefix = b"build_folder_held="
    if not line.startswith(prefix) or not line.endswith(b"\n"):
        return False
    try:
        reason = cast(object, json.loads(line.removeprefix(prefix)))
    except (ValueError, RecursionError):
        return False
    return isinstance(reason, str) and bool(reason.strip())


class MacFolderReceiptUnavailable(OSError):
    """The holder sent no complete folder receipt before transport loss or timeout."""


@contextmanager
def remote_fixed_folder(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                        repository: KnownRepository) -> Generator[copies.RemoteFixedFolder]:
    """Hold the remote folder from source transfer through result transfer."""
    from scripts.copies import copies

    identity = controller.claim_identity
    if not isinstance(identity, claim_state.ClaimIdentity):
        raise ValueError("a fixed build folder needs an exact claim")
    target = request.target or "mac"
    state = fixed_folder_record(identity, target, controller.claim_scope_key)
    command = ("~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_queue_run.py "
               + shlex.join(["hold-offload-folder", target, repository.policy_name, request.owner, str(state.path)]))
    with (
        ExitStack() as inventory,
        tempfile.TemporaryFile() as holder_errors,
        subprocess.Popen([*ssh_prefix(config), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=holder_errors, text=False) as holder,
    ):
        assert holder.stdin is not None and holder.stdout is not None
        deadline = time.monotonic() + config.probe_timeout_s
        armed = False
        cleared = False
        reply = b""
        try:
            with closing(bounded_output_lines(holder.stdout, lambda: deadline - time.monotonic())) as replies:
                line = b""
                try:
                    try:
                        _, line = next(replies, (RunStream.RUNNER, b""))
                    except TimeoutError as error:
                        if holder.poll() is None:
                            raise MacFolderReceiptUnavailable("the remote build folder receipt timed out") from error
                        raise ValueError("the remote build folder receipt timed out") from error
                    if line.startswith(b"build_folder_held="):
                        if not line.endswith(b"\n"):
                            raise ValueError("the remote host sent an incomplete build folder refusal")
                        if not reports_held_build_folder(line):
                            raise ValueError("the remote host sent an invalid build folder refusal")
                        raise BlockingIOError("the fixed build folder is held")
                    if not line.startswith(b"build_folder=") or not line.endswith(b"\n"):
                        raise ValueError("the remote host did not report its build folder")
                    value = cast(object, json.loads(line.removeprefix(b"build_folder=")))
                    if not isinstance(value, str) or not Path(value).is_absolute() or "\n" in value:
                        raise ValueError("the remote host reported an invalid build folder")
                except (ValueError, RecursionError) as error:
                    complete = line.endswith(b"\n")
                    if complete:
                        with suppress(BrokenPipeError):
                            holder.stdin.close()
                    try:
                        status = holder.wait(timeout=max(0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        if not complete:
                            raise MacFolderReceiptUnavailable("the remote build folder receipt timed out") from error
                        raise ValueError(f"{error} (the folder holder did not exit)") from error
                    _ = holder_errors.seek(0)
                    if (not complete and status == 255
                            and any(eligibility.ssh_transport_failed(diagnostic.decode(errors="replace").rstrip("\r\n"))
                                    for diagnostic in holder_errors)):
                        raise MacFolderReceiptUnavailable("SSH exited 255 before a valid build folder receipt") from error
                    raise ValueError(f"{error} (SSH exited {status})") from error
                path = Path(value)
                scope = request_repository_scope(request, repository)
                folder = copies.RemoteFixedFolder(request.owner, scope, config.host, value, request.holder_session)
                _ = inventory.enter_context(copies.remote_lease(folder))
                pending = pending_start_path(target, identity, scope_key=controller.claim_scope_key)
                pending.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomic(pending, pending_start_key(identity))
                armed = True
                _ = holder.stdin.write(b"+")
                holder.stdin.flush()
                _, confirmation = next(replies, (RunStream.RUNNER, b""))
                if confirmation != b"build_folder_confirmed\n":
                    raise ValueError("the remote host did not confirm the build folder lease")
                copies.record_remote_holder(folder)
                _ = inventory.callback(copies.unregister_remote, folder.host, folder.path)
                token = offload_fixed_folder.set(HeldOffloadFolder(path))
                try:
                    yield folder
                finally:
                    offload_fixed_folder.reset(token)
                    if (controller.fixed_clearance in (FixedOffloadClearance.PERMITTED,
                                                      FixedOffloadClearance.LAUNCH_REFUSED)
                            and isinstance(controller.pending, SettledDispatchOperations)):
                        deadline = time.monotonic() + config.leftover_timeout_s
                        with suppress(BrokenPipeError, TimeoutError):
                            _ = holder.stdin.write(b"\n")
                            holder.stdin.flush()
                            _, reply = next(replies, (RunStream.RUNNER, b""))
                            cleared = reply == b"build_folder_cleared\n"
        finally:
            holder_reported_held = False
            try:
                with suppress(BrokenPipeError):
                    holder.stdin.close()
                try:
                    _ = holder.wait(timeout=config.leftover_timeout_s)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    _ = holder.wait()
                else:
                    holder_reported_held = reports_held_build_folder(reply)
                _ = holder_errors.seek(0)
                with os.fdopen(os.dup(2), "wb") as diagnostics:
                    shutil.copyfileobj(holder_errors, diagnostics)
            finally:
                if cleared:
                    controller.fixed_clearance = FixedOffloadClearance.CONFIRMED
                elif holder_reported_held and controller.fixed_clearance is FixedOffloadClearance.LAUNCH_REFUSED:
                    # Claim release still has to settle the exact dispatch fence.
                    controller.fixed_clearance = FixedOffloadClearance.RETAINED_AFTER_LAUNCH_REFUSAL
                elif armed:
                    controller.pending = PendingStartOperation()
                    controller.attempt_evidence.cleanup = "unconfirmed"


_MAC_DISK_PROBE = (
    "free_bytes=$(" + free_space.important_usage_shell('"$HOME"') + ")\n"
    + 'free_gib=$(awk -v bytes="$free_bytes" \'BEGIN { if (bytes ~ /^[0-9]+$/) print bytes / 1073741824 }\')\n'
    + 'printf \'free_gib=%s\\nhost=%s\\n\' "$free_gib" "$(hostname -s)"'
)


def probe_script(repository: KnownRepository, target: str = "mac", slot: int = 1) -> str:
    del repository, target, slot
    if isinstance(fixed := offload_fixed_folder.get(), HeldOffloadFolder):
        from scripts.copies import copies

        folder = copies.quote_shell_path_parts(str(fixed.path))
        return f"test -d {folder} || exit 1\n" + _MAC_DISK_PROBE.replace('"$HOME"', folder)
    return _MAC_DISK_PROBE


def parse_probe(output: str) -> ProbeResult:
    values: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    try:
        free_gib = float(values["free_gib"])
        hostname = values["host"]
    except (KeyError, ValueError):
        return UNAVAILABLE_PROBE
    if not math.isfinite(free_gib) or not hostname:
        return UNAVAILABLE_PROBE
    return ProbeSnapshot(free_gib, hostname)


def claim_arguments(request: OffloadRequest, config: OffloadConfig, *,
                    retire_wait: bool = False,
                    mac_repository: claim_state.MacRepositoryIdentity | claim_state.NoSavedMacRepository
                    = claim_state.NO_SAVED_MAC_REPOSITORY) -> list[str]:
    copy_words = ["--copy"] if request.copy else []
    identity = (claim_state.ClaimIdentity(uuid.uuid4().hex, request.call_id, uuid.uuid4().hex)
                if isinstance(request.admission, UnclaimedMacRun) else request.admission.identity)
    if isinstance(request.placement, AssignedOffloadRequest):
        assignment = request.placement.assignment
        if isinstance(request.admission, UnclaimedMacRun):
            identity = claim_state.ClaimIdentity(execution_identity.assigned_claim_id(assignment.episode, assignment.attempt),
                                                 assignment.episode, assignment.attempt)
    session = (request.holder_session if isinstance(request.admission, UnclaimedMacRun)
               else claim_state.session_id(request.admission.submitting_session))
    if isinstance(request.placement, AssignedOffloadRequest):
        session = claim_state.session_id(request.placement.assignment.session)
    identity_words = ["--claim-id", identity.claim_id, "--episode", identity.episode, "--attempt", identity.attempt]
    selection = ["--target", request.target] if request.target else []
    handoff = (["--from-pid", str(request.admission.owner_pid)]
               if isinstance(request.admission, MacClaimFromWait) else [])
    return [
        str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).with_name("mac_test.py")),
        "claim",
        "--pid",
        str(os.getpid()),
        "--what",
        f"{request.verb} {request.package or 'workspace'}",
        "--worktree",
        str(request.repo_root),
        "--remote",
        config.host,
        *copy_words,
        *identity_words,
        *assigned_claim_arguments(request),
        "--identity", "--session", session,
        *selection,
        *handoff,
        *(["--retire-wait", request.call_id] if retire_wait else []),
        *(["--mac-repository", json.dumps(mac_repository.record())]
          if (retire_wait or isinstance(request.admission, UnclaimedMacRun))
          and isinstance(mac_repository, claim_state.MacRepositoryIdentity) else []),
    ]


def release_claim(
    controller: ProcessController, target: str = "", *,
    deadline: CommandTimeLimit | NoCommandTimeLimit = NO_COMMAND_TIME_LIMIT,
) -> ClaimReleaseConfirmed | ClaimReleaseUnconfirmed:
    if not isinstance(controller.pending, SettledDispatchOperations):
        return ClaimReleaseUnconfirmed("a claim or start operation remains pending")
    identity = controller.claim_identity
    if isinstance(identity, claim_state.NoClaimIdentity):
        return ClaimReleaseUnconfirmed("the exact claim identity is unavailable")
    release_deadline = (ClaimReleaseDeadline(time.monotonic() + deadline.seconds)
                        if isinstance(deadline, CommandTimeLimit) else deadline)
    result = controller.capture(
        [
            str(Path(__file__).resolve().parents[1] / "lib/py"),
            str(Path(__file__).with_name("mac_test.py")),
            "release",
            "--pid",
            str(os.getpid()),
            "--claim-id", identity.claim_id,
            "--episode", identity.episode,
            "--attempt", identity.attempt,
            *(["--settings", str(controller.claim_settings)] if isinstance(controller.claim_settings, Path) else []),
            *(["--target", target] if target else []),
            *(["--deadline-monotonic", str(release_deadline.expires_at)]
              if isinstance(release_deadline, ClaimReleaseDeadline) else []),
        ],
        release_deadline,
    )
    if isinstance(result, CommandOutput):
        if result.status == 0:
            controller.claim_identity = claim_state.NO_CLAIM_IDENTITY
        for line in result.stdout.splitlines():
            if line.startswith("copy_bytes="):
                transfers = cast(list[transfer_bytes.TransferBytes], json.loads(line.removeprefix("copy_bytes=")))
                controller.attempt_evidence.traffic.transfers.extend(transfers)

    if isinstance(result, CommandOutput) and result.status == 0:
        pending_start_path(target, identity, scope_key=controller.claim_scope_key).unlink(missing_ok=True)
        return ClaimReleaseConfirmed()
    return ClaimReleaseUnconfirmed("the provider did not confirm exact release")


def give_back_claim(controller: ProcessController, target: str = "") -> None:
    """Give a taken-over claim back to its ended owner when this cleanup cannot end it.

    The claim then shows an ended owner, so the watcher rechecks the Mac each pass.
    """
    identity = controller.claim_identity
    if (not isinstance(controller.pending, (SettledDispatchOperations, PendingStartOperation))
            or isinstance(identity, claim_state.NoClaimIdentity)):
        return
    result = controller.capture([
        str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).with_name("mac_test.py")),
        "give-back",
        "--pid", str(os.getpid()),
        "--claim-id", identity.claim_id,
        "--episode", identity.episode,
        "--attempt", identity.attempt,
        *(["--target", target] if target else []),
    ])
    if isinstance(result, CommandOutput) and result.status == 0:
        controller.claim_identity = claim_state.NO_CLAIM_IDENTITY
        # The watcher now owns cleanup of the saved start fence.
        controller.pending = SettledDispatchOperations()
    elif isinstance(result, CommandOutput):
        print(result.stderr.strip() or f"give-back exited {result.status}", file=sys.stderr)


def save_lost_native_fence(controller: ProcessController, target: str) -> bool:
    """Save the remote fence before returning the lost verdict."""
    identity = controller.claim_identity
    if not isinstance(identity, claim_state.ClaimIdentity):
        return False
    pid = os.getpid()
    start = process_identity.process_start(pid)
    if not isinstance(start, process_identity.Started):
        return False
    owner = claim_state.ClaimProcessOwner(pid, start.start)
    return claim_state.save_lost_mac_fence(claim_state.state_paths(target), identity, owner)


def assigned_claim_arguments(request: OffloadRequest) -> list[str]:
    if not isinstance(request.placement, AssignedOffloadRequest):
        return []
    from scripts.build_queue import admission_protocol as wire

    return ["--assignment", wire.encode_reply(wire.Assignment(request.placement.assignment)).strip()]


def read_claim_refusal(result: CommandOutput) -> MacClaimChildRefusal:
    check: WaitClaimCheck | NoWaitClaimCheck = NoWaitClaimCheck()
    error_lines = result.stderr.splitlines(keepends=True)
    for index, line in enumerate(error_lines):
        if not line.startswith(WAIT_CLAIM_CHECK_PREFIX):
            continue
        try:
            check = WaitClaimCheck(line.removeprefix(WAIT_CLAIM_CHECK_PREFIX).rstrip("\r\n"))
        except ValueError:
            continue
        del error_lines[index]
        break
    reason = "busy" if result.status == 11 else "state"
    return MacClaimChildRefusal(reason, result.stdout, "".join(error_lines), result.status, check)


def read_claim_answer(result: CapturedCommandResult, *,
                      expected: claim_state.ClaimIdentity | claim_state.NoClaimIdentity = claim_state.NO_CLAIM_IDENTITY,
                      assigned_slot: int = 0) -> MacClaimAnswer:
    if not isinstance(result, CommandOutput):
        return MacClaimNotConfirmed("state", "", "")
    if result.status == claim_state.LEGACY_WAIT_CLAIM_RELEASED:
        return LegacyWaitClaimReleased()
    if result.status == claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS:
        return MacClaimNotConfirmed(claim_state.MAC_HISTORY_KEY_UNAVAILABLE, result.stdout, result.stderr)
    slots = [line.removeprefix("slot: ") for line in result.stdout.splitlines() if line.startswith("slot: ")]
    if slots and (len(slots) != 1 or not slots[0].isascii() or not slots[0].isdecimal() or int(slots[0]) < 1):
        return MacClaimNotConfirmed("state", result.stdout, result.stderr)
    slot = int(slots[0]) if slots else 1
    if result.status in (0, 13) and isinstance(claim_state.reply_claim_identity(result.stdout), claim_state.NoClaimIdentity):
        return MacClaimNotConfirmed("state", result.stdout, result.stderr)
    if result.status == 0:
        if ((isinstance(expected, claim_state.ClaimIdentity)
             and claim_state.reply_claim_identity(result.stdout) != expected)
                or assigned_slot and slot != assigned_slot):
            return MacClaimNotConfirmed("state", result.stdout, result.stderr)
        return FreshMacClaim(slot)
    if result.status == 13:
        hosts = [line.removeprefix("leftovers: ").strip() for line in result.stdout.splitlines()
                 if line.startswith("leftovers: ")]
        if len(hosts) == 1 and hosts[0]:
            return TakenOverMacClaim(hosts[0], slot)
        return TakeoverHostUnreadable()
    if result.status == 10:
        return MacClaimNotConfirmed("blocked", result.stdout, result.stderr)
    return read_claim_refusal(result)


def probe_reachability(
    controller: ProcessController,
    config: OffloadConfig | eligibility.SshProbeSettings,
) -> HostReachability:
    """Check SSH reachability without creating or inspecting a repository."""
    result = controller.capture(
        [*ssh_prefix(config), "true"],
        CommandTimeLimit(config.probe_timeout_s),
    )
    if isinstance(result, CommandOutput) and result.status == 0:
        return ReachableHost()
    return UnreachableHost(f"SSH probe failed for {config.host}")


def trusted_linux_source(root: Path) -> bool:
    """Keep the local shell approval boundary before remote evaluation."""
    from scripts.lib import nix_env
    envrc = nix_env.nearest_envrc(root)
    if envrc is not None:
        if nix_env.trusted_envrc(envrc):
            return True
        return isinstance(nix_env.ensure(root), nix_env.Loaded)
    return nix_env.trusted_root(root) or nix_env.registered_worktree(root) or nix_env.generated_source(root)


class PublicToolParity(TypedDict):
    rustc: str
    nextest: str
    mend: str
    scripts_commit: str


@dataclass(frozen=True)
class UnavailableToolParity:
    """The sender could not read every public tool version."""


def expected_linux_parity(controller: ProcessController, config: OffloadConfig) -> PublicToolParity | UnavailableToolParity:
    """Compare public tools with configured pins or the sender's versions."""
    from scripts.mac_test.linux_runner import normalize_tool_version
    expected: dict[str, str] = {}
    commands = (("rustc", ["rustc", "-V"]),
                ("nextest", ["cargo", "nextest", "--version"]),
                ("mend", ["cargo", "mend", "--version"]),
                ("scripts_commit", ["git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "HEAD"]))
    for key, arguments in commands:
        value = config.values.get(f"parity.{key}", "")
        if not value:
            result = controller.capture(arguments, CommandTimeLimit(config.probe_timeout_s))
            if not isinstance(result, CommandOutput) or result.status != 0 or not result.stdout.strip():
                return UnavailableToolParity()
            value = result.stdout.strip()
        expected[key] = normalize_tool_version(value)
    return {"rustc": expected["rustc"], "nextest": expected["nextest"],
            "mend": expected["mend"], "scripts_commit": expected["scripts_commit"]}


def write_version_decline(target: str, repository_name: str) -> None:
    path = eligibility.linux_version_decline_path(target, repository_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(str(time.time()), encoding="utf-8")


def linux_version_declined_recently(target: str, repository_name: str, hold_s: float, now: float) -> bool:
    """Read whether this repository has a decline within the hold duration."""
    try:
        return 0 <= now - float(eligibility.linux_version_decline_path(target, repository_name).read_text()) < hold_s
    except (OSError, ValueError, UnicodeError):
        return False


def copy_tracked_scripts(controller: ProcessController, config: OffloadConfig) -> bool:
    """Send every tracked script and config file without Git metadata."""
    from scripts.copies import copies

    controller.copy_failure_detail = ""
    root = Path(__file__).resolve().parents[2]
    listing = controller.capture_copy(["git", "-C", str(root), "ls-files", "-z", "scripts", "config"])
    if not isinstance(listing, CommandOutput) or listing.status != 0:
        return False
    paths = [path for path in listing.stdout.split("\0") if path]
    # The sender must include the new tracked runner before target activation.
    if "scripts/mac_test/linux_runner.py" not in paths:
        return False
    for name in paths:
        path = root / name
        if not path.is_file() or path.is_symlink():
            return False
    clean = controller.capture_copy(["git", "-C", str(root), "diff", "HEAD", "--quiet", "--", *paths])
    if not isinstance(clean, CommandOutput) or clean.status != 0:
        return False
    expected = expected_linux_parity(controller, config)
    if isinstance(expected, UnavailableToolParity):
        return False
    commit = controller.capture_copy(["git", "-C", str(root), "rev-parse", "HEAD"],
                                CommandTimeLimit(config.probe_timeout_s))
    if not isinstance(commit, CommandOutput) or commit.status != 0 or commit.stdout.strip() != expected["scripts_commit"]:
        return False
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="target-scripts-") as manifest:
        _ = manifest.write("\n".join(paths) + "\n")
        manifest.flush()
        result = controller.capture_copy(["rsync", copies.RSYNC_RECEIVER_WRITE_TIME_FLAGS, "--compress", f"--files-from={manifest.name}",
                                     "-e", shlex.join(["ssh", *ssh_options(config.connection)]),
                                     f"{root}/", f"{config.host}:.claude/"])
    if not isinstance(result, CommandOutput) or result.status != 0:
        return False
    clean = controller.capture_copy(["git", "-C", str(root), "diff", "HEAD", "--quiet", "--", *paths])
    current_commit = controller.capture_copy(["git", "-C", str(root), "rev-parse", "HEAD"],
                                       CommandTimeLimit(config.probe_timeout_s))
    if (not isinstance(clean, CommandOutput) or clean.status != 0
            or not isinstance(current_commit, CommandOutput) or current_commit.status != 0
            or current_commit.stdout != commit.stdout):
        return False
    command = ("printf '%s\\n' " + shlex.quote(commit.stdout.strip())
               + ' > "$HOME/.claude/.build-target-script-commit"; printf "rc=%s\\n" "$?"')
    stamp = mac_transport.run_mac_command(ssh_prefix(config), command,
        lambda argv: controller.capture_copy(argv, CommandTimeLimit(config.probe_timeout_s)),
        marker=mac_transport.MacStatusMarker.RC)
    if isinstance(stamp, (mac_transport.MacCommandExited, mac_transport.MacCommandUnconfirmed)):
        if isinstance(stamp, mac_transport.MacCommandExited) and stamp.status == 0:
            return True
        detail = "; ".join(stamp.stderr.strip().splitlines())
        if not detail:
            detail = (f"stamp exited with status {stamp.status}" if isinstance(stamp, mac_transport.MacCommandExited)
                      else "the Mac did not confirm the stamp write")
        controller.copy_failure_detail = f"copy: ssh: {detail}"
    return False


def record_reachable(target: str, *, probe_started_ns: int) -> None:
    """Save the start time of the latest probe that answered after the last failure."""
    backoff = eligibility.backoff_path(target)
    mark = backoff.parent / "failed_probe"
    answer = backoff.with_name("last_probe_answer")
    started_at = probe_started_ns / 1_000_000_000
    try:
        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):
            for path in (mark, backoff):
                try:
                    if path.stat().st_mtime_ns >= probe_started_ns:
                        return
                except FileNotFoundError:
                    continue
            changed = mark.exists()
            mark.unlink(missing_ok=True)
            backoff.unlink(missing_ok=True)
            saved_at = 0.0
            with suppress(FileNotFoundError, ValueError):
                saved_at = float(answer.read_text(encoding="utf-8"))
            if not math.isfinite(saved_at) or saved_at < started_at:
                write_text_atomic(answer, f"{started_at}\n", new_file_mode=0o600)
    except BlockingIOError:
        return
    if changed:
        label = "Mac" if target in ("", "mac") else target
        print(f"mac_test: the {label} is reachable again", file=sys.stderr, flush=True)


def read_probe_machine_id(output: str) -> str | None:
    replies = [line.removeprefix("dispatch_mac_id=") for line in output.splitlines()
               if line.startswith("dispatch_mac_id=")]
    return claim_state.mac_machine_id(replies[0]) if len(replies) == 1 else None


def save_mac_watch_origin(controller: ProcessController, host: str, root: MacMirrorRoot, output: str) -> None:
    """Save the origin of this claim's prepared fence."""
    identity = controller.claim_identity
    repository = controller.mac_repository
    if not isinstance(identity, claim_state.ClaimIdentity) or not isinstance(repository, claim_state.MacMirrorIdentity):
        return
    machine_id = read_probe_machine_id(output)
    boots = [line.removeprefix("dispatch_mac_boot=") for line in output.splitlines()
             if line.startswith("dispatch_mac_boot=")]
    boot = claim_state.mac_attempt_boot(machine_id, boots[0] if len(boots) == 1 else "")
    origin: claim_state.MacWatchOrigin | None = (
        {"mirror_root": root.relative, "machine_id": machine_id} if machine_id is not None else None)
    if origin is not None and isinstance(boot, claim_state.MacAttemptBoot):
        origin["boot_session_uuid"] = boot.session_uuid
    paths = claim_state.state_paths(controller.claim_target)
    path = paths.claims / repository.claim_file
    with claim_state.locked(paths.lock):
        record = claim_state.read_run(path)
        if (isinstance(record, claim_state.NoRun) or "remote_host" not in record
                or record["remote_host"] != host or record["pid"] != os.getpid()
                or claim_state.claim_identity(record) != identity
                or record.get("mac_repository") != repository.record()):
            return
        if record.get("mac_watch_origin") != origin:
            if origin is None:
                _ = record.pop("mac_watch_origin", None)
            else:
                record["mac_watch_origin"] = origin
            write_text_atomic(path, json.dumps(record, separators=(",", ":")) + "\n")
        controller.mac_attempt_boot = boot


def _record_probe_failure(target: str, reason: str) -> UnavailableProbe:
    mark = eligibility.state_directory(target) / "failed_probe"
    try:
        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):
            changed = not mark.exists()
            write_text_atomic(mark, "failed\n")
    except BlockingIOError:
        return UNAVAILABLE_PROBE
    if changed:
        label = "Mac" if target in ("", "mac") else target
        print(f"mac_test: could not reach the {label}: {reason}", file=sys.stderr, flush=True)
    return UNAVAILABLE_PROBE


def _probe_failure_reason(result: mac_transport.MacCommandExited | mac_transport.MacCommandUnconfirmed
                          | CommandTimedOut | CommandCouldNotStart, timeout_s: float) -> str:
    if isinstance(result, CommandTimedOut):
        return f"SSH probe timed out after {timeout_s:g} s"
    if isinstance(result, CommandCouldNotStart):
        return f"SSH probe could not start (time limit {timeout_s:g} s)"
    status = result.status if isinstance(result, mac_transport.MacCommandExited) else result.ssh_status
    if status != 0:
        return next((line.strip() for line in reversed(result.stderr.splitlines()) if line.strip()),
                    f"SSH probe exited with status {status}")
    return "the probe answer could not be read"


_MAC_FIXED_CHECKOUT_PATTERN = r'''import re, sys
from pathlib import Path

record = Path(sys.argv[1])
try:
    checkout = record.read_text()
except FileNotFoundError:
    try:
        record.lstat()
    except FileNotFoundError:
        sys.exit(0)
    sys.exit("the saved build folder cannot be read")
if checkout.endswith("\n"):
    checkout = checkout[:-1]
if (not checkout.startswith("/") or checkout == "/" or ".." in Path(checkout).parts
        or any(character in checkout for character in "\0\r\n\t")):
    sys.exit("the saved build folder is invalid")
print("[/]" + re.sub(r"([.\[\]{}()*+?|^$\\])", r"\\\1", checkout[1:]))
'''


def probe_mac_host(controller: ProcessController, config: eligibility.SshProbeSettings, target: str,
                   claims: Sequence[MacClaimProbe],
                   ) -> MacHostProbeSnapshot | UnavailableProbe:
    """Read disk space and scan both checkout paths in one SSH command."""
    script = [_MAC_DISK_PROBE]
    timeout = config.probe_timeout_s
    if claims:
        if any(isinstance(claim.origin, SavedMacProbeOrigin) for claim in claims):
            script.append(shlex.join(["python3", "-I", "-S", "-c",
                                      "import sys\n" + MAC_MACHINE_ID_PROGRAM + REPORT_MAC_MACHINE_ID, str(timeout)]))
        script.append('if uid=$(id -u) && mac_file_records=$(lsof -n -P -a -u "$uid" -Fpn); then')
        script.append('lsof() { printf "%s\\n" "$mac_file_records"; }')
        pattern = shlex.quote(_MAC_FIXED_CHECKOUT_PATTERN)
        command_end = shlex.quote("([/'\"[:space:]]|$)")
        for index, claim in enumerate(claims):
            origin = claim.origin
            root = origin.mirror_root if isinstance(origin, SavedMacProbeOrigin) else None
            selector = mac_mirror_selector_script(KnownRepository(claim.mirror), NO_FIXED_OFFLOAD_FOLDER,
                                                  mirror_root=root, include_open_files=True)
            folder = remote_home_path(str(claim.folder.path))
            # Keep process results from either checkout. An idle result needs two clean scans.
            script.extend(("(", "scan_errors=$(", "{", selector, 'scan_status=0',
                'legacy_pids=$(select_leftovers) || scan_status=1',
                'fixed_pids=$(',
                f'fixed_pattern=$(python3 -I -S -c {pattern} {folder}) || exit 1',
                'if [ -n "$fixed_pattern" ]; then',
                f'mirror_command_pattern="$fixed_pattern"{command_end}',
                'mirror_file_pattern="^n$fixed_pattern(/|$)"',
                'select_leftovers',
                'fi',
                ') || scan_status=1',
                'if [ -z "$legacy_pids$fixed_pids" ]; then',
                'exit "$scan_status"',
                'fi',
                '''for pid in $(printf '%s\\n%s\\n' "$legacy_pids" "$fixed_pids"); do''',
                'start=$(ps -p "$pid" -o lstart=) || continue',
                f"""printf 'mirror_process={index}\\t%s\\t%s\\n' "$pid" "$start" """,
                'break',
                'done', 'exit 1', '} 2>&1 >&3',
                f""") && [ -z "$scan_errors" ] && printf 'mirror_empty={index}\\n'""",
                ') 3>&1 || :'))
        script.append("fi")
    started_ns = time.time_ns()
    result = mac_transport.run_mac_command(ssh_prefix(config), "\n".join(script),
                                           lambda argv: controller.capture(argv, CommandTimeLimit(timeout)))
    if isinstance(result, mac_transport.MacCommandExited) and result.status == 0:
        disk = parse_probe(result.output)
        if isinstance(disk, ProbeSnapshot):
            record_reachable(target, probe_started_ns=started_ns)
            machine_id = read_probe_machine_id(result.output)
            scans: dict[MacClaimProbe, MacMirrorProcess | MacClaimIdle] = {}
            for line in result.stdout.splitlines():
                label, _, payload = line.partition("=")
                if label not in ("mirror_process", "mirror_empty"):
                    continue
                index_text, tab, payload = payload.partition("\t")
                if not (index_text.isascii() and index_text.isdecimal()):
                    continue
                index = int(index_text)
                if index >= len(claims):
                    continue
                claim = claims[index]
                if isinstance(claim.origin, SavedMacProbeOrigin) and claim.origin.machine_id != machine_id:
                    continue
                if label == "mirror_empty" and not tab and not result.stderr:
                    _ = scans.setdefault(claim, MacClaimIdle())
                elif label == "mirror_process" and tab:
                    pid_text, _, start_time = payload.partition("\t")
                    if pid_text.isascii() and pid_text.isdecimal() and int(pid_text) > 0 and start_time.strip():
                        scans[claim] = MacMirrorProcess(int(pid_text), start_time.strip())
            return MacHostProbeSnapshot(disk, scans)
    return _record_probe_failure(target, _probe_failure_reason(result, timeout))


def probe_mac(
    controller: ProcessController,
    config: OffloadConfig | eligibility.SshProbeSettings,
    repository: KnownRepository,
    target: str = "mac",
    slot: int = 1,
) -> ProbeResult:
    def succeeded(probe: ProbeSnapshot) -> ProbeSnapshot:
        record_reachable(target, probe_started_ns=probe_started_ns)
        return probe

    if not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform):
        return UnavailableProbe(eligibility.LINUX_SSH_OFFLOAD_REFUSED)
    probe_started_ns = time.time_ns()
    script = probe_script(repository, target, slot)
    timeout_s = config.probe_timeout_s
    identity = controller.claim_identity
    watch_root = offload_mirror_root.get()
    if isinstance(identity, claim_state.ClaimIdentity):
        setup = ""
        if isinstance(offload_fixed_folder.get(), HeldOffloadFolder):
            setup = dispatch_fence_setup(identity, target, controller.claim_scope_key) + INHERIT_DISPATCH_FENCE
            prepare = (shlex.join(["python3", "-c", "import sys\n" + MAC_MACHINE_ID_PROGRAM + REPORT_MAC_ATTEMPT_BOOT,
                                   str(timeout_s)]) if watch_root is not None else ":")
        else:
            path = pending_start_path(target, identity, scope_key=controller.claim_scope_key)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, pending_start_key(identity))
            prepare = prepare_start_fence_command(identity, target, scope_key=controller.claim_scope_key,
                                                  machine_id_timeout=timeout_s if watch_root is not None else None)
        script = (setup + "(\n" + script + "\n)\nprobe_status=$?\n"
                  + "if [ \"$probe_status\" -eq 0 ]; then\n"
                  + prepare + " || exit 1\nfi\n"
                  + 'exit "$probe_status"')
    result = mac_transport.run_mac_command(ssh_prefix(config), script,
                                           lambda argv: controller.capture(argv, CommandTimeLimit(timeout_s)))
    if isinstance(result, mac_transport.MacCommandExited) and result.status == 0:
        probe = parse_probe(result.output)
        if isinstance(probe, ProbeSnapshot):
            if watch_root is not None:
                with suppress(OSError, claim_state.StateReadError):
                    save_mac_watch_origin(controller, config.host, watch_root, result.stdout)
            return succeeded(probe)
    return _record_probe_failure(target, _probe_failure_reason(result, timeout_s))


@dataclass(frozen=True)
class MacDiskReady:
    """The Mac meets the disk minimum."""

    free_gib: float


@dataclass(frozen=True)
class MacDiskShort:
    """The probe reports less free space than the floor."""

    free_gib: float
    floor_gib: float


def check_mac_disk_floor(probe: ProbeSnapshot, free_floor_gib: float) -> MacDiskReady | MacDiskShort:
    """Compare the probe reading with the floor."""
    if probe.free_gib >= free_floor_gib:
        return MacDiskReady(probe.free_gib)
    return MacDiskShort(probe.free_gib, free_floor_gib)


def mac_disk_floor(config: OffloadConfig | eligibility.SshProbeSettings) -> float:
    return (config.free_floor_gib if isinstance(config, OffloadConfig)
            else config.configuration.number("free_floor_gib"))


def mac_cleanup_seconds(config: OffloadConfig | eligibility.SshProbeSettings) -> float:
    """Seconds allowed for one Mac cleanup list or removal over SSH: the floor sweep and the after-run trim."""
    if isinstance(config, OffloadConfig):
        settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source
        return conf.read(settings).number("floor_sweep_timeout_s")
    return config.configuration.number("floor_sweep_timeout_s")


def after_verdict_seconds(config: OffloadConfig, request: OffloadRequest) -> float:
    """The leftover cleanup time, plus the trim time when the run trims its mirror after the verdict."""
    trims = not isinstance(request.fetch, FetchFolder) and not uses_target_dir(request.nextest_words)
    return config.leftover_timeout_s + (mac_cleanup_seconds(config) if trims else 0.0)


@dataclass(frozen=True)
class SweepShort:
    """The Mac remains below the disk minimum after the sweep."""

    free_gib: float


@dataclass(frozen=True)
class SweepFailed:
    """The final disk reading failed."""

    cause: str


MAC_FLOOR_CLEANUP_UNCONFIRMED = "Mac floor cleanup is unconfirmed"
MAC_FLOOR_CLEANUP_RECORD = "mac_floor_cleanup=complete"


def ensure_mac_disk_floor(
    controller: ProcessController, config: OffloadConfig | eligibility.SshProbeSettings, repository: KnownRepository,
    probe: ProbeSnapshot, target: str = "mac", slot: int = 1,
) -> MacDiskReady | SweepShort | SweepFailed:
    """Run one shared floor sweep, then read the Mac disk space again."""
    floor = mac_disk_floor(config)
    disk = check_mac_disk_floor(probe, floor)
    if isinstance(disk, MacDiskReady):
        return disk
    owner = _CAPTURE_OWNER.get() or controller
    try:
        directory = eligibility.state_directory()
        directory.mkdir(parents=True, exist_ok=True)
        # Keep the inode stable so every waiter uses the same lock.
        path = directory / f"floor-sweep-{quote(config.host, safe='')}.lock"
        with path.open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if owner.floor_lock_mode is FloorLockMode.RETURN_SHORT:
                    return SweepShort(disk.free_gib)
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                _ = lock.seek(0)
                _ = lock.truncate()
                _ = lock.write(f"floor sweep was interrupted. {MAC_FLOOR_CLEANUP_UNCONFIRMED}")
                lock.flush()
                timeout = mac_cleanup_seconds(config)
                reserve = min(timeout / 2, config.connect_timeout_s + config.probe_timeout_s)
                mac_deadline = time.time() + (timeout - reserve)
                sweep_command = ("~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py "
                                 + f"--mac-floor-deadline {mac_deadline} --floor-only --host mac")
                # The dedicated terminal lets the Mac supervisor detect a closed connection.
                result = mac_transport.run_mac_command(
                    ["ssh", "-n", "-tt", "-S", "none", *ssh_options(config), config.host], sweep_command,
                    lambda argv: controller.capture(argv, CommandTimeLimit(timeout)))
                if isinstance(result, CommandTimedOut):
                    cause = f"floor sweep timed out after {timeout:g} s. {MAC_FLOOR_CLEANUP_UNCONFIRMED}"
                elif isinstance(result, CommandCouldNotStart):
                    cause = "floor sweep could not start"
                elif isinstance(result, mac_transport.MacCommandUnconfirmed):
                    detail = " ".join((result.stdout + "\n" + result.stderr).split())
                    cause = "floor sweep returned no valid status" + (f": {detail}" if detail else "")
                    cause += f". {MAC_FLOOR_CLEANUP_UNCONFIRMED}"
                elif result.status != 0:
                    output = result.output.rstrip("\n").splitlines()
                    confirmed = output[-1:] == [MAC_FLOOR_CLEANUP_RECORD]
                    if confirmed:
                        del output[-1]
                    if result.status == 124:
                        cause = "floor sweep timed out on the Mac"
                    else:
                        detail = " ".join("\n".join((*output, result.stderr)).split())
                        cause = f"floor sweep exited with status {result.status}" + (f": {detail}" if detail else "")
                    if not confirmed or result.status == 255:
                        cause += f". {MAC_FLOOR_CLEANUP_UNCONFIRMED}"
                else:
                    cause = "ok"
                _ = lock.seek(0)
                _ = lock.truncate()
                _ = lock.write(cause)
                lock.flush()
            _ = lock.seek(0)
            cause = lock.read() or f"floor sweep result missing. {MAC_FLOOR_CLEANUP_UNCONFIRMED}"
    except (OSError, ValueError) as error:
        cause = f"floor sweep unavailable: {error}"
    if cause != "ok":
        print(f"mac_test: {cause}", file=sys.stderr, flush=True)
    try:
        after = probe_mac(controller, config, repository, target, slot)
    except (OSError, ValueError) as error:
        if isinstance(error, conf.Unusable) and isinstance(config, eligibility.SshProbeSettings):
            raise
        return SweepFailed(f"Mac disk reading failed after the floor sweep: {error}")
    if not isinstance(after, ProbeSnapshot):
        return SweepFailed("Mac disk reading failed after the floor sweep")
    disk = check_mac_disk_floor(after, floor)
    return SweepShort(disk.free_gib) if isinstance(disk, MacDiskShort) else disk


def ignored_paths(
    controller: ProcessController, repo_root: Path
) -> IgnoredPathListingResult:
    result = controller.capture_copy(
        [
            "git",
            "-C",
            str(repo_root),
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "-z",
        ]
    )
    if not isinstance(result, CommandOutput) or result.status != 0:
        return IGNORED_PATH_LISTING_FAILED
    return tuple(path for path in result.stdout.split("\0") if path)


def escape_rsync_filter_path(path: str) -> str:
    escaped = ""
    for character in path:
        if character in "\\*?[":
            escaped += "\\"
        escaped += character
    return escaped


# No trailing slash: a gate checkout's target is a symlink to the gate cache, not a folder.
MIRROR_EXCLUDES = "/.git\n/target\n"


@contextmanager
def mirror_exclude_file(ignored: tuple[str, ...]) -> Generator[Path, None, None]:
    """Write the rsync filter that keeps the mirror's own and git-ignored paths out of a copy."""
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="mac-test-exclude-", delete=False
    ) as exclude_file:
        exclude_path = Path(exclude_file.name)
        try:
            _ = exclude_file.write(MIRROR_EXCLUDES)
            for path in ignored:
                _ = exclude_file.write(f"/{escape_rsync_filter_path(path)}\n")
            exclude_file.flush()
            yield exclude_path
        finally:
            exclude_path.unlink(missing_ok=True)


def after_mac_floor_group(mirror_path: str, command: str) -> str:
    program = ("import sys; from scripts.lint.sweep import run_after_mac_floor_group; "
               + "run_after_mac_floor_group(bytes.fromhex(sys.argv[1]).decode(), sys.argv[2:])")
    arguments = shlex.join(["-B", "-c", program, mirror_path.encode().hex()])
    return f"~/.claude/scripts/lib/py {arguments} {command}"


def mac_floor_rsync(mirror_path: str, arguments: list[str], *, fence_setup: str = "") -> list[str]:
    """Take the shared lease in the remote rsync receiver or sender."""
    prefix = "--rsync-path="
    fence = fence_setup + "exec " if fence_setup else ""
    for index, value in enumerate(arguments):
        if value.startswith(prefix):
            remote = after_mac_floor_group(mirror_path, value.removeprefix(prefix))
            return [*arguments[:index], prefix + fence + remote, *arguments[index + 1:]]
    return [*arguments[:-2], prefix + fence + after_mac_floor_group(mirror_path, "rsync"), *arguments[-2:]]


def copy_tree(
    controller: ProcessController,
    config: OffloadConfig,
    request: OffloadRequest,
    repository: KnownRepository,
) -> bool:
    from scripts.copies import copies

    controller.copy_failure_detail = ""
    controller.copy_link_interrupted = False
    controller.copy_refusal = NoMirrorBusyRefusal()
    ignored = () if isinstance(request.source, StagedDocSnapshot) else ignored_paths(controller, request.repo_root)
    if isinstance(ignored, IgnoredPathListingFailed):
        return False
    receiver_setup = ""
    fixed = isinstance(offload_fixed_folder.get(), HeldOffloadFolder)
    if fixed:
        ignored = (*ignored, ".linux-run.json")
        identity = controller.claim_identity
        if not isinstance(identity, claim_state.ClaimIdentity):
            raise ValueError("a fixed source transfer needs an exact claim")
        receiver_setup = (dispatch_fence_setup(identity, request.target, controller.claim_scope_key)
                          + INHERIT_DISPATCH_FENCE)
    mirror = request_remote_folder(config, request, repository)
    try:
        with mirror_exclude_file(ignored) as exclude_path:
            refusal_key = uuid.uuid4().hex
            mac = target_config.uses_legacy_mac_layout(
                eligibility.configured_ssh_target(request.target or "mac").platform)
            arguments = copies.remote_rsync(
                request.source_root, mirror, exclude_path, ssh_options(config.connection),
                receiver_setup="" if mac else receiver_setup, protect_fixed_recovery=fixed, refusal_key=refusal_key)
            if mac:
                arguments = mac_floor_rsync(mirror.path, arguments, fence_setup=receiver_setup)
            result = controller.capture_copy(arguments)
            if isinstance(result, CommandOutput):
                # These rsync statuses include a cut connection or a stopped receiver.
                controller.copy_link_interrupted = result.status in (10, 12, 20, 30, 35, 255)
                with cancellation.deferred_stops():
                    for line in result.stderr.splitlines():
                        cancellation.check()
                        if result.status != 0:
                            refusal = mirror_busy_refusal(line, refusal_key)
                            if isinstance(refusal, MirrorBusyRefusal):
                                controller.copy_refusal = refusal
                            elif isinstance(controller.copy_refusal, NoMirrorBusyRefusal) and legacy_mirror_busy_line(line):
                                controller.copy_refusal = MirrorBusyRefusal(UnreadableMacHolder())
                        if line.startswith("mac_test: waiting for the Mac floor sweep"):
                            print(line, file=sys.stderr, flush=True)
            return isinstance(result, CommandOutput) and result.status == 0
    except OSError as error:
        controller.copy_failure_detail = f"copy: {error}"
        return False


def copy_tree_with_key(
    controller: ProcessController,
    config: OffloadConfig,
    request: OffloadRequest,
    repository: KnownRepository,
) -> CopiedTree | TreeCopyFailed:
    before = read_tree_key(request.source_root)
    if not copy_tree(controller, config, request, repository):
        return TreeCopyFailed(controller.copy_failure_detail, controller.copy_refusal)
    after = read_tree_key(request.source_root)
    if isinstance(before, KnownTreeKey) and isinstance(after, KnownTreeKey) and before == after:
        return CopiedTree(before)
    return CopiedTree(UNAVAILABLE_TREE_KEY)


def nextest_words_with_skip(
    words: tuple[str, ...], skip_expression: str, *, insert_filter: bool = False
) -> tuple[str, ...]:
    if not skip_expression:
        return words
    from scripts.mac_test import linux_runner
    return linux_runner.nextest_words_with_skip(words, skip_expression, insert_filter=insert_filter)


def runner_values(config: OffloadConfig, target: str) -> dict[str, str]:
    return {**config.values, 'selected_target': target,
            'pinned_target': os.environ.get('BUILDLOG_PINNED_TARGET', '')}


def uses_target_dir(words: Sequence[str]) -> bool:
    return any(word == "--target-dir" or word.startswith("--target-dir=") for word in words)


def remote_cleanup_command(config: OffloadConfig, request: OffloadRequest, repository: KnownRepository) -> str:
    """Trim the mirror budget before the run releases its lease.

    The cleanup runs after the verdict line. It writes only markers: any other line would clear the verdict.
    """
    if uses_target_dir(request.nextest_words):
        return "echo mac_cleanup=skipped"
    from scripts.copies import copies

    budget = config.values.get(f"mac_budget_gib.{repository.name}", config.default_target_budget_gib)
    mirror = remote_mirror(repository, request.target, request.slot)
    shell_path = copies.quote_shell_path_parts if Path(mirror).is_absolute() else copies.mac_mirror_shell_path
    mirror_word = shell_path(mirror)
    target = shell_path(f"{mirror}/target")
    program = """\
import sys
from scripts.lib import conf
from scripts.lib.display_text import display_field
from scripts.lint import sweep

config = conf.read("lint")
try:
    recent_minutes = config.number(sweep.RECENT_KEY)
except conf.Unusable as error:
    reason = str(error).removeprefix(f"{config.source}: ")
    sys.exit(display_field(f"cannot read Mac trim settings: {reason} ({config.source})"))
sys.exit(sweep.sweep_workspace(sys.argv[1], config, False, recent_minutes,
                               mac_trim=sweep.MacRunTrim.LEASED_MIRROR))
"""
    program_word = shlex.quote(f"exec({program!r})")
    return (
        f'{{ if cd {mirror_word}; then '
        + 'trim_started=$(date +%s); '
        + 'trim_report=$( { '
        + f'if PYTHONUNBUFFERED=1 LINT_SWEEP_BUDGET_GIB={shlex.quote(budget)} "$HOME/.claude/scripts/lib/py" '
        + f'-B -c {program_word} {target}; then '
        + 'trim_status=0; else trim_status=$?; fi; '
        + """printf '\\n%s\\n' "$trim_status"; } 2>&1 | LC_ALL=C awk '"""
        + r'{ sub(/\r$/, "") } /[^[:space:]]/ { detail = last; last = $0 } '
        + 'END { gsub(/[^ -~]+/, " ", detail); '
        + f'if (length(detail) > {floor_claims.DIAGNOSTIC_FIELD_CHARS}) '
        + 'detail = substr(detail, 1, 119) "..." substr(detail, length(detail) - 117); '
        + """printf "%s %s", last, detail }') """
        + "|| trim_report='1 cannot read trim output'; "
        + 'trim_status=${trim_report%% *}; trim_detail=${trim_report#* }; '
        + 'trim_elapsed=$(( $(date +%s) - trim_started )); '
        + f'if trim_size=$(du -sk {target} 2>/dev/null); then '
        + 'trim_size=${trim_size%%[[:space:]]*}; '
        + f'over_budget=$(awk -v size="$trim_size" -v budget={shlex.quote(budget)} '
        + "'BEGIN { print (size > budget * 1048576) ? \"yes\" : \"no\" }'); "
        + 'else trim_size=unknown; over_budget=unknown; fi; '
        + 'if [ "$over_budget" = yes ] && [ "$trim_status" -eq 0 ]; then trim_status=1; '
        + 'trim_detail="${trim_detail:-output above budget after trim}"; fi; '
        + "printf 'mac_trim=status=%s elapsed_seconds=%s over_budget=%s size_kib=%s budget_gib=%s detail=%s\\n' "
        + f'"$trim_status" "$trim_elapsed" "$over_budget" "$trim_size" {shlex.quote(budget)} "$trim_detail"; '
        + 'if [ "$trim_status" -eq 0 ]; then echo mac_cleanup=kept; '
        + 'else echo mac_cleanup="$trim_status"; fi; '
        + "else echo mac_cleanup=$?; fi; } 2>/dev/null"
    )


def remote_test_command(
    config: OffloadConfig,
    request: OffloadRequest,
    repository: KnownRepository,
    sent_tree_key: TreeKey = UNAVAILABLE_TREE_KEY,
    *, history_key: str = store.UNKNOWN_IDENTITY, native_verdict: NativeMacVerdictChannel | None = None,
    fetch_prepared_by_mirror: bool = False,
) -> str:
    clear_environment = (result_environment.read_policy().clear_remote_environment()
                         if request.verb == "nextest" and request.environment else "")
    folder = remote_mirror(repository, request.target, request.slot)
    fixed = Path(folder).is_absolute()
    budget = config.values.get(
        f"mac_budget_gib.{repository.name}", config.default_target_budget_gib
    )
    words = request.nextest_words
    if request.verb == "nextest":
        words = nextest_words_with_skip(words, config.values.get(f"mac_skip.{repository.name}", ""))
    invocation = shlex.join([request.verb, *words])
    sent_tree = (
        f"BUILDLOG_SENT_TREE_KEY={shlex.quote(sent_tree_key.value)} "
        if isinstance(sent_tree_key, KnownTreeKey) else ""
    )
    repo_identity = (f"BUILDLOG_REPO_IDENTITY={shlex.quote(history_key)} "
                     if history_key and history_key != store.UNKNOWN_IDENTITY else "")
    target = remote_home_path(f"{folder}/target")
    custom_target = uses_target_dir(words)
    if isinstance(request.fetch, FetchFolder):
        cleanup_command = "echo mac_cleanup=kept"
    else:
        cleanup_command = remote_cleanup_command(config, request, repository)
    abandoned_sessions = ""
    if not custom_target:
        abandoned_sessions = removal_script(target, config.abandoned_session_minutes) + " && "
    forced_config = "LINT_CONFIG_FORCE=1 " if request.verb == "doc" else ""
    clear_fetch = ""
    if isinstance(request.fetch, FetchFolder) and not fetch_prepared_by_mirror:
        program = "\n".join((
            "import sys",
            "from scripts.copies.copies import CopyError, clear_mirror_fetch_folder",
            "try:",
            "    clear_mirror_fetch_folder(sys.argv[1])",
            "except (CopyError, OSError, ValueError) as error:",
            '    sys.exit(f"mac_test: {error}")',
        ))
        clear_fetch = f'"$HOME/.claude/scripts/lib/py" -c {shlex.join([program, request.fetch.value])} && '
    environment = "".join(f"{name}={shlex.quote(value)} " for name, value in request.environment)
    run_id = f"BUILDLOG_RUN={shlex.quote(request.run_id)} " if request.run_id else ""
    clear_environment = clear_environment + " && " if clear_environment else ""
    # The Mac cargo gate passes a placed run; its folder stays ahead of the real cargo.
    mac_placement = (
        "MAC_PLACEMENT=" + shlex.quote(request.placement.assignment.episode + "/" + request.placement.assignment.attempt) + " "
        if isinstance(request.placement, AssignedOffloadRequest) else ""
    )
    capture = ""
    if request.verb == "nextest":
        limits = nextest_log.output_limits(config.settings)
        if native_verdict is None:
            capture = nextest_log.capture_function(limits) + " && "
            report_status = f" || echo {MAC_NEXTTEST_SETUP_FAILURE}"
        else:
            reporter = native_verdict.reporter()
            capture = (f'run_nextest_logged() {{ {reporter} nextest '
                       + f'{limits.tail_bytes} {limits.summary_bytes} "$@"; }} && ')
            report_status = f" || {reporter} setup"
    else:
        report_status = "; echo mac_exit=$?" if native_verdict is None else f'; {native_verdict.reporter()} "$?"'
    runner = "run_nextest_logged " if capture else ""
    target_check = ""
    if fixed and custom_target:
        program = ("import sys; from pathlib import Path; from scripts.lib.build_folders import fixed_cargo_folder; "
                   "print(fixed_cargo_folder(Path(sys.argv[1]), Path(sys.argv[2])))")
        arguments = shlex.join([program, folder, build_folders.cargo_target_argument(words)])
        target_check = f'fixed_target=$("$HOME/.claude/scripts/lib/py" -c {arguments}) && '
        target = '"$fixed_target"'
    cargo_output = f"CARGO_TARGET_DIR={target} CARGO_BUILD_BUILD_DIR={target} " if fixed else ""
    return (
        f"cd {shlex.quote(folder)} && {target_check}"
        f"{abandoned_sessions}{clear_fetch}{clear_environment}{capture}{environment}"
        f'PATH="{MAC_CARGO_GATE_BIN}:$HOME/.cargo/bin:$PATH" '
        f"{mac_placement}{run_id}{cargo_output}"
        "BUILDLOG_CALLER=verify-mac "
        f"BUILDLOG_PINNED_TARGET={shlex.quote(os.environ.get('BUILDLOG_PINNED_TARGET', ''))} "
        f"{repo_identity}"
        f"BUILDLOG_CALL_ID={shlex.quote(request.call_id)} "
        f"{sent_tree}"
        "BUILDLOG_SYNC=1 "
        "LINT_SKIP_SWEEP=1 "
        f"{forced_config}"
        f"LINT_SWEEP_BUDGET_GIB={shlex.quote(budget)} "
        f"MACOSX_DEPLOYMENT_TARGET={MACOSX_DEPLOYMENT_TARGET} "
        f"{runner}~/.claude/scripts/lint/lint {invocation}{report_status}; {cleanup_command}"
    )


def plain_fetch_folder(value: str) -> bool:
    folder = value.removesuffix("/")
    return (
        re.fullmatch(r"[A-Za-z0-9_./-]+", folder) is not None
        and not folder.startswith(("/", "-"))
        and all(part not in ("", ".", "..") for part in folder.split("/"))
    )


def fetch_word(result: FetchResult) -> str:
    if isinstance(result, Fetched):
        return "fetched"
    if isinstance(result, FetchMissing):
        return "missing"
    if isinstance(result, FetchTooLarge):
        return "too_large"
    if isinstance(result, FetchFailed):
        return "failed"
    return "not_run"


def report_fetch(folder: FetchFolder, result: FetchResult) -> None:
    if isinstance(result, Fetched):
        print(f"mac_test: fetched {folder.value} from the Mac to {result.path} ({result.kib} KiB)")
        return
    if isinstance(result, FetchMissing):
        reason = f"{folder.value} is missing on the Mac"
    elif isinstance(result, FetchTooLarge):
        reason = f"{folder.value} is {result.kib} KiB, over the {result.limit_mib:g} MiB limit"
    elif isinstance(result, FetchFailed):
        reason = result.reason
    else:
        reason = "the Mac run did not report a test status"
    print(f"mac_test: nothing fetched: {reason}")


def fetch_size_command(repository: KnownRepository, target: str, slot: int, folder: FetchFolder) -> str:
    """Check the fetch folder and report its size in KiB."""
    mirror = remote_mirror(repository, target, slot)
    if target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform):
        from scripts.copies import copies

        mirror_word = copies.quote_shell_path_parts(mirror)
    else:
        mirror_word = shlex.quote(mirror)
    quoted = shlex.quote(folder.value)
    return (
        f"cd {mirror_word} && if [ -d {quoted} ]; then "
        + f"if size=$(du -sk {quoted}); then "
        + "printf 'fetch_kib=%s\\nrc=0\\n' \"${size%%[[:space:]]*}\"; else exit 1; fi; "
        + "else printf 'fetch=missing\\nrc=0\\n'; fi"
    )


def fetch_folder(
    controller: ProcessController,
    config: OffloadConfig,
    request: OffloadRequest,
    repository: KnownRepository,
    *,
    fence_setup: str = "",
) -> FetchResult:
    """Fetch under the run's claim, publishing only a complete per-call folder."""
    folder = request.fetch
    if not isinstance(folder, FetchFolder):
        return FetchNotRun()
    # The call ID becomes a local directory component, never a path supplied to SSH.
    if re.fullmatch(r"[A-Za-z0-9_.-]+", request.call_id) is None or request.call_id in (".", ".."):
        return FetchFailed("the call ID is not a directory name")
    fetched = eligibility.state_directory(request.target) / "fetched"
    destination = fetched / request.call_id
    partial = fetched / f"{request.call_id}.partial"
    with ExitStack() as publication:
        return fetch_into_folder(controller, config, request, repository, folder, destination, partial,
                                 publication, fence_setup=fence_setup)


def fetch_into_folder(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                      repository: KnownRepository, folder: FetchFolder, destination: Path, partial: Path,
                      publication: ExitStack, *, fence_setup: str) -> FetchResult:
    from scripts.lib import session_move

    fetched = destination.parent
    cleanup: tuple[int, int] | None = None
    try:
        _ = publication.enter_context(build_folders.hold_path_changes((destination, partial)))
        fetched.mkdir(parents=True, exist_ok=True)
        parent = publication.enter_context(session_move.open_directory(fetched.resolve(strict=True)))
        mount = session_move.mount_identity(parent)
        oldest = time.time() - config.fetch_retention_days * 24 * 60 * 60
        with cancellation.deferred_stops():
            for name in os.listdir(parent):
                cancellation.check()
                observed = session_move.stat_at(parent, name)
                if observed is None or observed.st_mtime >= oldest:
                    continue
                entry = fetched / name
                with suppress(build_folders.PublicationNameHeld, FileNotFoundError):
                    with build_folders.hold_path_changes((entry,)):
                        session_move.require_parent_path(fetched.resolve(strict=True), parent)
                        current = session_move.stat_at(parent, name)
                        if current is None or not os.path.samestat(observed, current) or current.st_mtime >= oldest:
                            continue
                        if stat.S_ISDIR(current.st_mode):
                            with session_move.child_directory(parent, name, mount=mount) as expired:
                                if os.path.samestat(current, os.fstat(expired)):
                                    session_move.remove_tree(parent, name, expired, mount)
                        else:
                            os.unlink(name, dir_fd=parent)
        if any(session_move.stat_at(parent, name) is not None for name in (destination.name, partial.name)):
            return FetchDestinationOccupied("the fetched destination already exists")
        mirror = remote_mirror(repository, request.target, request.slot)
        mac = target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(request.target or "mac").platform)
        size_command = fetch_size_command(repository, request.target, request.slot, folder)
        timeout = config.probe_timeout_s
        if mac:
            settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source
            timeout += conf.read(settings).number("floor_sweep_timeout_s")
            size_command = after_mac_floor_group(mirror, shlex.join(["/bin/sh", "-c", size_command]))
        size = mac_transport.run_mac_command(ssh_prefix(config), fence_setup + size_command,
                                             lambda argv: controller.capture(argv, CommandTimeLimit(timeout)),
                                             marker=mac_transport.MacStatusMarker.RC, final_marker=True)
        if not isinstance(size, mac_transport.MacCommandExited) or size.status != 0:
            return FetchFailed("the Mac folder size could not be read")
        if size.output.strip() == "fetch=missing":
            return FetchMissing()
        measured = re.fullmatch(r"fetch_kib=([0-9]+)\r?\n", size.output)
        if measured is None:
            return FetchFailed("the Mac folder size was not usable")
        kib = int(measured.group(1))
        if kib > config.fetch_limit_mib * 1024:
            return FetchTooLarge(kib, config.fetch_limit_mib)
        session_move.require_parent_path(fetched.resolve(strict=True), parent)
        os.mkdir(partial.name, dir_fd=parent)
        observed = os.stat(partial.name, dir_fd=parent, follow_symlinks=False)
        opened = publication.enter_context(session_move.child_directory(parent, partial.name, mount=mount))
        if not os.path.samestat(observed, os.fstat(opened)):
            raise ValueError(f"{partial}: the partial folder changed")
        cleanup = (parent, opened)
        landing = partial / folder.value
        destination_fd = publication.enter_context(
            session_move.destination_parent(opened, partial, landing / "entry", create=True))
        child_landing = "." if sys.platform == "darwin" else str(git_files.descriptor_path(destination_fd))
        check_fetch_partial(fetched, parent, partial.name, opened)
        session_move.require_parent_path(landing.resolve(strict=True), destination_fd)
        arguments = [
            "rsync", "-rlp", "--compress", "--safe-links", "-e", shlex.join(["ssh", *ssh_options(config.connection)]),
            f"{config.host}:{shlex.quote(mirror + '/' + folder.value)}/", f"{child_landing}/",
        ]
        if mac:
            arguments = mac_floor_rsync(mirror, arguments, fence_setup=fence_setup)
        elif fence_setup:
            arguments.insert(-2, f"--rsync-path={fence_setup}exec rsync")
        if sys.platform == "darwin":
            copied = controller.capture(arguments, directory_fd=destination_fd)
        else:
            copied = controller.capture(arguments, pass_fds=(destination_fd,))
        if not isinstance(copied, CommandOutput) or copied.status != 0:
            return FetchFailed("the folder copy from the Mac failed")
        check_fetch_partial(fetched, parent, partial.name, opened)
        session_move.require_parent_path(landing.resolve(strict=True), destination_fd)
        try:
            session_move.rename_exclusive(parent, partial.name, parent, destination.name)
        except FileExistsError:
            return FetchFailed("the fetched destination already exists")
        cleanup = None
        return Fetched(destination / folder.value, kib)
    except (OSError, ValueError) as error:
        return FetchFailed(str(error))
    finally:
        if cleanup is not None:
            parent, opened = cleanup
            try:
                check_fetch_partial(fetched, parent, partial.name, opened)
                session_move.remove_tree(parent, partial.name, opened, session_move.mount_identity(parent))
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                print(f"mac_test: kept {partial}: {error}", file=sys.stderr)


def check_fetch_partial(fetched: Path, parent: int, name: str, partial: int) -> None:
    from scripts.lib.session_move import require_parent_path

    require_parent_path(fetched.resolve(strict=True), parent)
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(current, os.fstat(partial)):
        raise ValueError(f"{fetched / name}: the partial folder changed")


def return_fix(
    controller: ProcessController,
    config: OffloadConfig,
    request: OffloadRequest,
    repository: KnownRepository,
    sent_tree_key: TreeKey,
) -> FixResult:
    """Bring a passed Mac fix pass back under the run's claim.

    The worktree receives the files only when its tree key still equals the key
    the copy sent. Any other worktree keeps its own edits, and natedev repairs it.
    In a repository that cargo-berth configures, only the paths that this
    worktree's reservations hold are written (fix_return.hold_filter).
    """
    from scripts.mac_test import floor_claims

    if not isinstance(sent_tree_key, KnownTreeKey):
        return fix_return.FixRefused("the copy sent no tree key")
    ignored = ignored_paths(controller, request.repo_root)
    if isinstance(ignored, IgnoredPathListingFailed):
        return fix_return.FixFailed("git did not list the ignored paths")
    mirror_path = remote_mirror(repository, request.target, request.slot)
    mirror = shlex.quote(mirror_path)
    transport = ["-e", shlex.join(["ssh", *ssh_options(config.connection)])]
    sender = "rsync"
    if target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(request.target or "mac").platform):
        sender = after_mac_floor_group(mirror_path, sender)
    if isinstance(offload_fixed_folder.get(), HeldOffloadFolder):
        identity = controller.claim_identity
        if not isinstance(identity, claim_state.ClaimIdentity):
            return fix_return.FixFailed("the fixed folder has no exact claim")
        setup = dispatch_fence_setup(identity, request.target, controller.claim_scope_key)
        sender = setup + INHERIT_DISPATCH_FENCE + "exec " + sender
    if sender != "rsync":
        transport.append(f"--rsync-path={sender}")
    metadata = [f"--exclude=/{name}" for name in floor_claims.MIRROR_METADATA]
    root = request.repo_root
    try:
        with mirror_exclude_file(ignored) as exclude_path:
            listing = controller.capture([
                "rsync", "-rlpc", "--dry-run", "--itemize-changes", "--delete", *metadata,
                f"--exclude-from={exclude_path}", *transport, f"{config.host}:{mirror}/", f"{root}/",
            ])
        if not isinstance(listing, CommandOutput) or listing.status != 0:
            return fix_return.FixFailed("the Mac mirror could not be compared with the worktree")
        changes = fix_return.parse_itemized(listing.stdout)
        if isinstance(changes, fix_return.MirrorChanges):
            changes = fix_return.without_ignored(root, changes)
        if isinstance(changes, fix_return.FixFailed):
            return changes
        if not changes.changed and not changes.removed:
            return fix_return.FixNone()
        with tempfile.TemporaryDirectory(prefix="mac-fix-") as staging:
            if changes.changed:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="mac-fix-files-") as names:
                    _ = names.write("".join(f"{path}\n" for path in changes.changed))
                    names.flush()
                    fetched = controller.capture([
                        "rsync", "-lpc", "--files-from", names.name, *transport,
                        f"{config.host}:{mirror}/", f"{staging}/",
                    ])
                if not isinstance(fetched, CommandOutput) or fetched.status != 0:
                    return fix_return.FixFailed("the changed files could not be fetched from the Mac")
            return fix_return.apply_fix(root, Path(staging), changes,
                                        lambda: read_tree_key(root) == sent_tree_key)
    except OSError as error:
        return fix_return.FixFailed(str(error))


def report_fix(result: FixResult) -> None:
    if isinstance(result, fix_return.FixApplied):
        count = len(result.changed) + len(result.removed)
        files = f"{count} file{'s' if count != 1 else ''}"
        print(f"mac_test: the Mac fix pass wrote {files} into the worktree and could not write the fixes below"
              if result.withheld else f"mac_test: the Mac fix pass passed; wrote {files} into the worktree")
    elif isinstance(result, fix_return.FixNone):
        print("mac_test: the Mac fix pass passed and changed no file")
    elif isinstance(result, (fix_return.FixRefused, fix_return.FixFailed)):
        print(f"mac_test: the Mac fix pass passed, but no file was written: {result.reason}; natedev repairs the tree")
    for line in fix_return.withheld_lines(result, "mac_test: "):
        print(line)


def extended_regex_literal(text: str) -> str:
    """Match text literally in pgrep's and awk's extended regular expressions.

    A character that is special inside a bracket (`]`, `^`, `\\`) matches any
    character instead, which can only widen the selection by that position.
    """
    return "".join(
        character if character.isalnum() or character in "_-/"
        else "." if character in "]^\\"
        else f"[{character}]"
        for character in text
    )


def mirror_selector_script(scope: MirrorScope, target: str = "mac", slot: int = 1, *,
                           mirror_root: MacMirrorRoot | None = None) -> str:
    """Define select_leftovers for the user's processes that use the checkout.

    Restrict each repository to its mirror. Use brackets around the first character to exclude the pattern assignment.
    """
    fixed = offload_fixed_folder.get()
    if not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform):
        if not isinstance(scope, KnownRepository):
            raise ValueError("Linux cleanup requires a repository and slot")
        from scripts.mac_test import linux_runner
        folder = (Path(remote_mirror(scope, target, slot)) if isinstance(fixed, NoFixedOffloadFolder)
                  else fixed.path)
        return linux_runner.mirror_selector_script(str(folder), require_boot_identity=folder.is_absolute())
    return mac_mirror_selector_script(scope, fixed, mirror_root=mirror_root, include_open_files=False)


def mac_mirror_selector_script(scope: MirrorScope, fixed: HeldOffloadFolder | RecordedOffloadCheckout | NoFixedOffloadFolder, *,
                               mirror_root: MacMirrorRoot | None = None, include_open_files: bool) -> str:
    if not isinstance(fixed, NoFixedOffloadFolder):
        mirror = "[/]" + extended_regex_literal(str(fixed.path)[1:])
        command_pattern = f"{mirror}([/'\"[:space:]]|$)"
        file_pattern = f"^n{mirror}(/|$)"
    else:
        root = (mirror_root if mirror_root is not None else mac_mirror_root()).relative
        mirror = f"[{root[0]}]" + root[1:].replace(".", "[.]")
        if isinstance(scope, KnownRepository):
            mirror += "/" + extended_regex_literal(scope.name)
            command_pattern = f"{mirror}([/'\"[:space:]]|$)"
        else:
            command_pattern = f"{mirror}/"
        file_pattern = f"^n.*/{mirror}(/|$)"
    file_scope = "" if include_open_files else " -d cwd"
    return (
        f"mirror_command_pattern={shlex.quote(command_pattern)}\n"
        + f"mirror_file_pattern={shlex.quote(file_pattern)}\n"
        + r'''select_leftovers() {
    for tool in pgrep lsof id awk; do
        if ! command -v "$tool" >/dev/null; then
            printf 'the checkout scan requires %s\n' "$tool" >&2
            return 1
        fi
    done
    uid=$(id -u) || return 1
    if command_pids=$(pgrep -u "$uid" -f "$mirror_command_pattern"); then
        :
    else
        selector_result=$?
        [ "$selector_result" -eq 1 ] || return 1
    fi
'''
        # -n and -P skip host and port name lookups; with them a full Mac scan takes 21 s, not under 1 s.
        + f'    file_records=$(lsof -n -P -a -u "$uid"{file_scope} -Fpn) || return 1\n'
        + r'''\
    file_pids=$(printf '%s\n' "$file_records" | MAC_FILE_PATTERN="$mirror_file_pattern" awk '
        /^p/ { pid = substr($0, 2) }
        $0 ~ ENVIRON["MAC_FILE_PATTERN"] { print pid }
    ') || return 1
    printf '%s\n%s\n' "$command_pids" "$file_pids" | awk '/^[0-9]+$/ && !seen[$0]++ { print }'
}
'''
    )


@dataclass(frozen=True)
class RecordedOffloadCheckout:
    """The exact checkout to inspect before clearing a retained attempt."""
    path: Path


@dataclass(frozen=True)
class MissingSavedCheckout:
    """The saved checkout record is absent."""


def read_fixed_folder_record(record: SavedOffloadFolder) -> RecordedOffloadCheckout:
    """Read the exact folder that the recorded attempt held."""
    folder = Path(record.path.read_text().removesuffix("\n"))
    if not folder.is_absolute() or ".." in folder.parts or "\n" in str(folder):
        raise ValueError(f"{record.path}: the saved build folder is invalid")
    return RecordedOffloadCheckout(folder)


def hold_fixed_folder_changes(checkout: Path, record: Path) -> AbstractContextManager[build_folders.PublicationHold]:
    """Hold the fixed checkout, its keep file, and its dispatch record."""
    return build_folders.hold_path_changes((checkout, build_folders.copy_keep_file(checkout),
                                            record, record.with_suffix(".lock")))


@contextmanager
def retire_fixed_offload_fence(fence: Path) -> Generator[None]:
    """Exclude source and test work during clearance. Retire the fence on success."""
    try:
        lock = fence.open("r")
    except FileNotFoundError:
        yield
        return
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(fence.stat(), os.fstat(lock.fileno())):
            raise BlockingIOError(f"{fence}: the dispatch fence changed")
        yield
        fence.unlink(missing_ok=True)


def capture_fixed_folder_scan(command: list[str], *, timeout: float | None = None) -> CommandOutput:
    """Capture the scan receipt with its original line boundaries."""
    from scripts.lib import process_supervisor

    if timeout is None:
        timeout = eligibility.read_target_settings().number("leftover_timeout_s")
    with process_supervisor.launch(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False,
                                  pass_fds=build_folders.held_build_folder_descriptors()) as scan:
        output, errors = scan.communicate(timeout=timeout)
        status = scan.wait(0)
    diagnostics = errors.decode(errors="replace")
    if HOST_PLATFORM == "linux":
        remaining: list[str] = []
        for line in diagnostics.splitlines(keepends=True):
            if re.fullmatch(r"Linux clearance scan skipped [0-9]+ processes\n", line):
                print(line, end="", file=sys.stderr, flush=True)
            else:
                remaining.append(line)
        diagnostics = "".join(remaining)
    return CommandOutput(status, output.decode(errors="replace"), diagnostics)


def fixed_folder_selector_script(checkout: Path, *, include_open_files: bool) -> str:
    """Use the platform of the host that runs the scan."""
    match HOST_PLATFORM:
        case "darwin":
            return mac_mirror_selector_script(KnownRepository(checkout.parent.name), RecordedOffloadCheckout(checkout),
                                              include_open_files=include_open_files)
        case "linux":
            from scripts.mac_test import linux_runner

            source = str(Path(linux_runner.__file__).resolve().parents[2])
            program = f"import sys; sys.path.insert(0, {source!r}); " + linux_runner.slot_selector_program(
                require_boot_identity=True, include_open_files=include_open_files)
            command = shlex.join([sys.executable, "-I", "-B", "-c", program, str(checkout)])
            return f"select_leftovers() {{\n    {command}\n}}\n"
        case platform:
            raise BlockingIOError(f"{checkout}: the clearance scan does not support {platform}")


def _mac_open_file_holders_remain(output: str) -> bool:
    """Keep command matches and open-file holders with unverified executables."""
    pids = output.splitlines()
    if not pids:
        return False
    if "command-match" in pids:
        return True
    try:
        executable = MacProcessExecutable()
    except (AttributeError, OSError):
        return True
    for text in pids:
        if not text.isascii() or not text.isdecimal():
            return True
        try:
            pid = int(text)
        except ValueError:
            return True
        try:
            if pid <= 0 or not executable(pid).startswith("/System/"):
                return True
        except OSError:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except (OSError, OverflowError):
                pass
            return True
    return False


def _scan_fixed_folder_clearance(checkout: Path, *, timeout: float | None = None) -> LeftoverCheckResult:
    selector = fixed_folder_selector_script(checkout, include_open_files=True)
    if HOST_PLATFORM == "darwin":
        checks = ('select_leftovers || exit "$?"\n'
                  + 'if [ -n "$command_pids" ]; then printf "command-match\\n"; fi\n')
    else:
        checks = SELECT_LEFTOVERS + COUNT_LEFTOVERS
    result = capture_fixed_folder_scan(["sh", "-c", selector + "\n" + checks], timeout=timeout)
    if result.status or result.stderr:
        return LeftoverCheckFailed(result.stderr)
    if HOST_PLATFORM == "darwin":
        if _mac_open_file_holders_remain(result.stdout):
            return LeftoversRemain(UnresolvedLeftoverCount())
        return LeftoversEnded()
    parsed = parse_leftover_check(result.stdout)
    return LeftoverCheckFailed("") if isinstance(parsed, LeftoverCheckFailed) else parsed


def check_fixed_folder_clearance(checkout: Path, *, timeout: float | None = None) -> None:
    """Check open files while the caller holds the folder and fence locks."""
    try:
        result = _scan_fixed_folder_clearance(checkout, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise BlockingIOError(f"{checkout}: the clearance scan timed out") from error
    if not isinstance(result, LeftoversEnded):
        detail = result.reason.strip() if isinstance(result, LeftoverCheckFailed) else ""
        raise BlockingIOError(f"{checkout}: {detail or 'the checkout can still have work'}")


@contextmanager
def hold_saved_folder_names(record: SavedOffloadFolder) -> Generator[RecordedOffloadCheckout | MissingSavedCheckout]:
    """Hold the saved folder names through clearance and fence retirement."""
    try:
        folder = read_fixed_folder_record(record)
    except FileNotFoundError:
        with build_folders.hold_path_changes((record.path, record.path.with_suffix(".lock"))):
            if os.path.lexists(record.path):
                raise BlockingIOError(f"{record.path}: the saved build folder changed")
            yield MissingSavedCheckout()
        return
    with hold_fixed_folder_changes(folder.path, record.path):
        if read_fixed_folder_record(record) != folder:
            raise BlockingIOError(f"{record.path}: the saved build folder changed")
        yield folder


def clear_saved_folder(record: SavedOffloadFolder, folder: RecordedOffloadCheckout | MissingSavedCheckout, *,
                       timeout: float | None = None) -> None:
    """Clear a saved folder while the caller holds its prefix and fence."""
    if isinstance(folder, MissingSavedCheckout):
        return
    with build_folders.fixed_folder_cleanup_lease(folder.path, record.path) as lease:
        if read_fixed_folder_record(record) != folder:
            raise BlockingIOError(f"{record.path}: the saved build folder changed")
        if isinstance(lease, build_folders.HeldFixedFolderCleanup):
            if timeout is None:
                check_fixed_folder_clearance(folder.path)
            else:
                check_fixed_folder_clearance(folder.path, timeout=timeout)
            lease.clear_keep()
            sync_folder(folder.path.parent)
        record.path.unlink(missing_ok=True)
        sync_folder(record.path.parent)


def clear_fixed_folder_record(record: SavedOffloadFolder) -> None:
    """Clear the keep file for a saved attempt after confirmed clearance."""
    with hold_saved_folder_names(record) as folder, retire_fixed_offload_fence(record.path.with_suffix(".lock")):
        clear_saved_folder(record, folder)


class SavedFolderRecovery(Enum):
    OBSERVE = "observe"
    CLEAR = "clear"


@dataclass(frozen=True)
class ReclaimIdleFixedFolder:
    """Recover an exact folder only when no work remains."""
    checkout: Path


def recover_fixed_offload_folder(record: SavedOffloadFolder, checks: str, *,
                                 recovery: SavedFolderRecovery | ReclaimIdleFixedFolder) -> int:
    """Select, stop, and clear work only while the saved attempt owns the folder."""
    try:
        folder = read_fixed_folder_record(record)
    except FileNotFoundError:
        if isinstance(recovery, ReclaimIdleFixedFolder):
            raise BlockingIOError(f"{record.path}: the saved attempt disappeared") from None
        print("leftovers=0\nrc=0", flush=True)
        return 0
    if isinstance(recovery, ReclaimIdleFixedFolder) and recovery.checkout != folder.path:
        raise BlockingIOError(f"{record.path}: the saved attempt names a different folder")
    with ExitStack() as locks:
        if recovery is not SavedFolderRecovery.OBSERVE:
            _ = locks.enter_context(hold_fixed_folder_changes(folder.path, record.path))
        lease = locks.enter_context(build_folders.fixed_folder_cleanup_lease(folder.path, record.path))
        fence = record.path.with_suffix(".lock")
        output = "leftovers=0\nrc=0\n"
        if isinstance(recovery, ReclaimIdleFixedFolder):
            if not isinstance(lease, build_folders.HeldFixedFolderCleanup):
                raise BlockingIOError(f"{record.path}: the keep file changed")
            _ = locks.enter_context(retire_fixed_offload_fence(fence))
            try:
                clearance = _scan_fixed_folder_clearance(folder.path)
            except subprocess.TimeoutExpired as error:
                raise BlockingIOError(f"{record.path}: the saved attempt scan timed out") from error
            if not isinstance(clearance, LeftoversEnded):
                if isinstance(clearance, LeftoverCheckFailed) and clearance.reason:
                    print(clearance.reason, file=sys.stderr, end="", flush=True)
                raise BlockingIOError(f"{record.path}: the saved attempt can still have work")
        elif isinstance(lease, build_folders.HeldFixedFolderCleanup):
            selector = fixed_folder_selector_script(folder.path, include_open_files=False)
            command = ["sh", "-c", selector + "\n" + checks]
            raw = subprocess.run(command, stdout=subprocess.PIPE,
                                 check=False, pass_fds=build_folders.held_build_folder_descriptors())
            output = raw.stdout.decode(errors="replace")
            if raw.returncode or not isinstance(parse_leftover_check(output), LeftoversEnded):
                print(output, end="", flush=True)
                return raw.returncode
        if recovery is not SavedFolderRecovery.OBSERVE:
            if recovery is SavedFolderRecovery.CLEAR:
                _ = locks.enter_context(retire_fixed_offload_fence(fence))
            if isinstance(lease, build_folders.HeldFixedFolderCleanup):
                if recovery is SavedFolderRecovery.CLEAR:
                    check_fixed_folder_clearance(folder.path)
                lease.clear_keep()
            record.path.unlink(missing_ok=True)
        if isinstance(recovery, SavedFolderRecovery):
            print(output, end="", flush=True)
        return 0


SELECT_LEFTOVERS = 'leftover_pids=$(select_leftovers) || exit "$?"\n'
COUNT_LEFTOVERS = r'''leftover_count=$(printf '%s\n' "$leftover_pids" | awk 'NF { count++ } END { print count+0 }') || exit 1
printf 'leftovers=%s\nrc=0\n' "$leftover_count"
'''


def recover_idle_fixed_offload_folder(checkout: Path, target: str) -> bool:
    """Recover the saved attempt under the local folder and fence locks."""
    kept = build_folders.read_fixed_folder_keep(checkout)
    if isinstance(kept, build_folders.FixedFolderKeepAbsent):
        return False
    root = Path.home() / start_fence_directory(target)
    record = Path(kept.reason)
    if (record.parent.parent != root or record.suffix != ".folder" or not record.is_file()
            or record.resolve() != record):
        return False
    return recover_fixed_offload_folder(SavedOffloadFolder(record), SELECT_LEFTOVERS + COUNT_LEFTOVERS,
                                        recovery=ReclaimIdleFixedFolder(checkout)) == 0


class LeftoverCheckMode(Enum):
    OBSERVE = "observe"
    OBSERVE_RESTARTED_ATTEMPT = "observe-restarted-attempt"
    OBSERVE_RESTARTED_MIRROR = "observe-restarted-mirror"
    SIGNAL_MIRROR_PROCESSES = "signal-mirror-processes"
    STOP_FENCE_GROUPS = "stop-fence-groups"


def leftover_check_script(repository: MirrorScope, target: str = "mac", slot: int = 1, *,
                          mode: LeftoverCheckMode, fence: Path | None = None,
                          mirror_root: MacMirrorRoot | None = None, saved_folder: SavedOffloadFolder | NoFixedOffloadFolder = NO_FIXED_OFFLOAD_FOLDER) -> str:
    checks = ""
    if isinstance(saved_folder, NoFixedOffloadFolder) and fence is not None:
        saved_folder = SavedOffloadFolder(fence.with_suffix(".folder"))
    may_signal = mode is LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES
    if may_signal and isinstance(saved_folder, SavedOffloadFolder):
        pending = claim_state.state_paths(target).directory / "pending-starts" / saved_folder.path.stem
        may_signal = not mirror_observation_required(pending)
    if isinstance(repository, KnownRepository) and may_signal:
        checks += r'''leftover_pids=$(select_leftovers) || exit "$?"
printf '%s\n' "$leftover_pids" | while IFS= read -r leftover_pid; do
    [ -n "$leftover_pid" ] && kill "$leftover_pid" 2>/dev/null
done
sleep 1 || exit 1
leftover_pids=$(select_leftovers) || exit "$?"
printf '%s\n' "$leftover_pids" | while IFS= read -r leftover_pid; do
    [ -n "$leftover_pid" ] && kill -9 "$leftover_pid" 2>/dev/null
done
'''
    checks += SELECT_LEFTOVERS
    if fence is not None:
        program = FENCE_HOLDER_PROGRAM + '''import pathlib, sys
path = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()
try:
    for pid in fence_holders(path):
        print(pid.decode())
except OSError as error:
    sys.exit(str(error))
'''
        command = shlex.join(["python3", "-c", program, str(fence).encode().hex()])
        checks += f"fence_pids=$({command}) || exit 1\n"
        checks += r'''leftover_pids=$(printf '%s\n%s\n' "$leftover_pids" "$fence_pids" | awk '/^[0-9]+$/ && !seen[$0]++ { print }') || exit 1
'''
    checks += COUNT_LEFTOVERS
    if (mode is LeftoverCheckMode.OBSERVE_RESTARTED_MIRROR
            and target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform)):
        selector = mac_mirror_selector_script(repository, NO_FIXED_OFFLOAD_FOLDER, mirror_root=mirror_root,
                                              include_open_files=True)
        return selector + "\n" + checks
    script = mirror_selector_script(repository, target, slot, mirror_root=mirror_root) + "\n" + checks
    if mode in (LeftoverCheckMode.OBSERVE_RESTARTED_ATTEMPT, LeftoverCheckMode.OBSERVE_RESTARTED_MIRROR):
        return script
    if isinstance(saved_folder, SavedOffloadFolder) and isinstance(offload_fixed_folder.get(), NoFixedOffloadFolder):
        program = """import sys
from pathlib import Path
from scripts.mac_test import offload
record, checks, recovery = sys.argv[1:]
try:
    status = offload.recover_fixed_offload_folder(offload.SavedOffloadFolder(Path(record)),
        checks, recovery=offload.SavedFolderRecovery(recovery))
except (OSError, ValueError) as error:
    sys.exit(str(error))
sys.exit(status)
"""
        path = remote_home_path(str(saved_folder.path))
        recovery = SavedFolderRecovery.OBSERVE if mode is LeftoverCheckMode.OBSERVE else SavedFolderRecovery.CLEAR
        arguments = shlex.join([checks, recovery.value])
        script = (f"if [ -e {path} ] || [ -L {path} ]; then\n"
                  + f'    "$HOME/.claude/scripts/lib/py" -c {shlex.quote(program)} {path} {arguments} || exit $?\n'
                  + "else\n" + script + "fi\n")
    if mode is LeftoverCheckMode.STOP_FENCE_GROUPS and fence is not None:
        stop = shlex.join(["python3", "-c", STOP_FENCE_GROUPS_PROGRAM, str(fence).encode().hex()])
        script = stop + " || exit 1\n" + script
    return script


def parse_leftover_check(output: str) -> LeftoverCheckResult:
    receipt = mac_transport.read_mac_status(0, output, "", final_marker=True)
    if not isinstance(receipt, mac_transport.MacCommandExited) or receipt.status != 0:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    return parse_leftover_count(receipt.output)


def parse_leftover_count(output: str) -> LeftoverCheckResult:
    counts = [line.removeprefix("leftovers=").removesuffix("\r")
              for line in output.split("\n")[:-1] if line.startswith("leftovers=")]
    if len(counts) != 1:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    count_text, = counts
    if not count_text.isascii() or not count_text.isdecimal():
        return LeftoverCheckFailed("the leftover check answer could not be read")
    try:
        count = int(count_text)
    except ValueError:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    return LeftoversEnded() if count == 0 else LeftoversRemain(count)


@dataclass(frozen=True)
class LeftoverObservation:
    """The observation holds the cleanup result and original output."""
    result: LeftoverCheckResult
    output: str


def read_leftovers(config: SshConnectionSettings, host: str, script: str,
                   target: str, *,
                   release_deadline: ClaimReleaseDeadline | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
                   ) -> LeftoverObservation:
    """End and count one mirror's work without exposing the check to a second signal."""
    timeout = (release_deadline.remaining() if isinstance(release_deadline, ClaimReleaseDeadline)
               else config.leftover_timeout_s)
    if timeout <= 0:
        return LeftoverObservation(LeftoverCheckFailed("the claim release deadline expired before SSH"), "")

    def capture(arguments: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
    prefix = ["ssh", *ssh_options(config), host]
    try:
        result = mac_transport.run_mac_command(prefix, script, capture, marker=mac_transport.MacStatusMarker.RC,
                                               final_marker=True)
    except subprocess.TimeoutExpired:
        return LeftoverObservation(LeftoverCheckFailed(f"SSH leftover check timed out after {timeout:g} s"), "")
    except OSError:
        return LeftoverObservation(LeftoverCheckFailed(f"SSH leftover check could not start (time limit {timeout:g} s)"), "")
    ledger = transfer_bytes.active_transfers.get()
    if isinstance(ledger, transfer_bytes.TransferLedger):
        ledger.observe("ssh_cleanup", [*prefix, script], result.stdout, result.stderr)
    if isinstance(result, mac_transport.MacCommandExited):
        status = result.status
        answer = parse_leftover_count(result.output)
    else:
        status = result.ssh_status
        if status and not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(target or "mac").platform):
            from scripts.mac_test import linux_runner

            if status == linux_runner.SLOT_PROCESSES_UNRESOLVED:
                return LeftoverObservation(LeftoversRemain(UnresolvedLeftoverCount()), result.stdout)
        answer = LeftoverCheckFailed("the leftover check answer could not be read")
    if status != 0:
        reason = " ".join(result.stderr.split()) or f"SSH cleanup exited with status {status}"
        return LeftoverObservation(LeftoverCheckFailed(reason), result.stdout)
    if isinstance(answer, LeftoverCheckFailed) and (reason := " ".join(result.stderr.split())):
        return LeftoverObservation(LeftoverCheckFailed(reason), result.stdout)
    return LeftoverObservation(answer, result.stdout)


def check_leftovers(config: SshConnectionSettings, host: str, repository: MirrorScope,
                   target: str = "mac", slot: int = 1, *,
                   saved_folder: SavedOffloadFolder | NoFixedOffloadFolder = NO_FIXED_OFFLOAD_FOLDER,
                   fence_setup: str = "", observe: bool = False) -> LeftoverCheckResult:
    """End and count one mirror's work on its recorded host."""
    mode = LeftoverCheckMode.OBSERVE if observe else LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES
    script = leftover_check_script(repository, target, slot, mode=mode, saved_folder=saved_folder)
    return read_leftovers(config, host, fence_setup + script, target).result


def settle_pending_start(controller: ProcessController, config: OffloadConfig, host: str,
                         repository: MirrorScope, target: str = "mac", slot: int = 1, *, observe: bool = False
                         ) -> StartSettled | StartUnsettled:
    """Keep the claim until the remote fence prevents a delayed start."""
    identity = controller.claim_identity
    if not isinstance(identity, claim_state.ClaimIdentity):
        return StartUnsettled("the exact start identity is unavailable", LeftoverCheckFailed("the exact start identity is unavailable"))
    try:
        connection = eligibility.read_connection_settings(config.source)
    except (OSError, ValueError) as error:
        return StartUnsettled(str(error), LeftoverCheckFailed(f"cleanup settings unavailable: {error}"))
    if isinstance(offload_fixed_folder.get(), HeldOffloadFolder):
        setup = dispatch_fence_setup(identity, target, controller.claim_scope_key)
        observe = observe or mirror_observation_required(pending_start_path(target, identity, scope_key=controller.claim_scope_key))
        checked = check_leftovers(connection, host, repository, target, slot, fence_setup=setup, observe=observe)
        if isinstance(checked, LeftoversEnded):
            controller.pending = SettledDispatchOperations()
            return StartSettled(checked)
        return StartUnsettled("the original remote start has not settled", checked)
    record = fixed_folder_record(identity, target, controller.claim_scope_key)
    mode = LeftoverCheckMode.OBSERVE if observe else LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES
    checks = leftover_check_script(repository, target, slot, mode=mode, saved_folder=record)
    command = start_fence_command(identity, target, settle=True, scope_key=controller.claim_scope_key) + " || exit 1\n" + checks
    observed = read_leftovers(connection, host, command, target)
    if (isinstance(observed.result, LeftoversEnded)
            and "dispatch_start_settled=" + pending_start_key(identity) in observed.output.splitlines()):
        controller.pending = SettledDispatchOperations()
        if isinstance(offload_fixed_folder.get(), NoFixedOffloadFolder):
            forget_settled_start(pending_start_path(target, identity, scope_key=controller.claim_scope_key))
        return StartSettled(observed.result)
    return StartUnsettled("the original remote start has not settled", observed.result)


MAC_RECONNECT_PROGRAM = MAC_MACHINE_ID_PROGRAM + MAC_BOOT_SESSION_PROGRAM + '''import fcntl, pathlib, sys

original_boot, relative, expected_machine, limit = sys.argv[1:]
base = pathlib.Path.home() / relative
timeout = float(limit) / 2
machine_id = mac_machine_id(timeout)
if machine_id != expected_machine:
    sys.exit(0)
boot_session_uuid = mac_boot_session_uuid(timeout)
if not re.fullmatch("[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", boot_session_uuid):
    sys.exit(0)
print("dispatch_mac_id=" + machine_id, flush=True)
print("dispatch_mac_boot=" + boot_session_uuid, flush=True)
if original_boot and boot_session_uuid.lower() != original_boot:
    print("dispatch_reconnect_end=" + base.name, flush=True)
    sys.exit(0)
try:
    with base.with_suffix(".lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            state = "running"
        else:
            state = "prepared"
except FileNotFoundError:
    state = "missing"
print("dispatch_reconnect=" + base.name + " " + state, flush=True)
try:
    verdict = base.with_suffix(".verdict").open("rb")
except FileNotFoundError:
    pass
else:
    with verdict:
        sys.stdout.buffer.write(verdict.read(128))
print("dispatch_reconnect_end=" + base.name, flush=True)
'''


def reconnect_mac_attempt(controller: ProcessController, config: OffloadConfig | eligibility.SshProbeSettings,
                          target: str, deadline: float, *,
                          verdict_already_received: bool = False, allow_same_boot: bool = False,
                          watching_claim: bool = False,
                          ) -> MacAttemptSameBoot | MacAttemptRestarted | MacReconnectIdentityUnavailable:
    """Observe the original attempt without changing its remote fence."""
    identity = controller.claim_identity
    boot = controller.mac_attempt_boot
    if not isinstance(identity, claim_state.ClaimIdentity) or not isinstance(boot, claim_state.MacAttemptBoot):
        return MacReconnectProbeRefused(detail="the original Mac boot is unavailable")
    timeout = min(config.probe_timeout_s, deadline - time.monotonic())
    if timeout <= 0:
        return MacReconnectIdentityUnavailable()
    relative = start_fence_relative(identity, target, scope_key=controller.claim_scope_key)
    original_boot = boot.session_uuid if verdict_already_received or watching_claim else ""
    command = shlex.join(["python3", "-c", MAC_RECONNECT_PROGRAM, original_boot,
                         str(relative), boot.machine_id, str(timeout)])
    probe_started_ns = time.time_ns()
    try:
        if watching_claim:
            observed = mac_transport.run_mac_command(
                ssh_prefix(config), command + " && printf 'rc=0\\n'",
                lambda argv: subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                            check=False, timeout=timeout),
                marker=mac_transport.MacStatusMarker.RC, final_marker=True)
            refused = MacReconnectProbeRefused(detail="the boot probe did not confirm the saved Mac")
            if not isinstance(observed, mac_transport.MacCommandExited) or observed.status != 0:
                return refused
            output = observed.output
            transport_failed = False
        else:
            reply = subprocess.run([*ssh_prefix(config), command], stdin=subprocess.DEVNULL,
                                   capture_output=True, check=False, timeout=timeout)
            errors = reply.stderr
            transport_failed = (reply.returncode == 255
                                and any(map(eligibility.ssh_transport_failed, errors.decode(errors="replace").splitlines())))
            refused = MacReconnectProbeRefused.from_ssh_exit(reply)
            if any(map(eligibility.ssh_local_error, errors.decode(errors="replace").splitlines())):
                return refused
            output = reply.stdout.decode(errors="replace")
    except subprocess.TimeoutExpired as error:
        if verdict_already_received and not error.stdout and not error.stderr:
            return MacReconnectIdentityUnavailable(no_reply=True)
        return MacReconnectProbeRefused(detail="the boot probe timed out")
    except OSError as error:
        return MacReconnectProbeRefused(detail=f"the boot probe could not start: {error}")
    if time.monotonic() >= deadline and not verdict_already_received:
        return refused
    if not output:
        return MacReconnectIdentityUnavailable(no_reply=True) if transport_failed else refused
    machine, _, rest = output.partition("\n")
    session, _, rest = rest.partition("\n")
    body, end, tail = rest.partition(f"dispatch_reconnect_end={relative.name}\n")
    if not (machine == f"dispatch_mac_id={boot.machine_id}" and session.startswith("dispatch_mac_boot=")
            and end and not tail):
        if verdict_already_received and transport_failed and not end:
            return MacReconnectIdentityUnavailable(no_reply=True)
        return refused
    current = claim_state.mac_attempt_boot(boot.machine_id, session.removeprefix("dispatch_mac_boot="))
    if isinstance(current, claim_state.MacAttemptBootUnavailable):
        return refused
    if (verdict_already_received or watching_claim) and current != boot:
        if body:
            return refused
        if not watching_claim:
            record_reachable(target, probe_started_ns=probe_started_ns)
        return MacAttemptRestarted(current, MISSING_MAC_STATUS, time.time())
    prefix = f"dispatch_reconnect={relative.name} "
    fence, newline, status = body.partition("\n")
    if not newline or not fence.startswith(prefix):
        return refused
    try:
        fence_state = MacFenceState(fence.removeprefix(prefix))
    except ValueError:
        return refused
    if verdict_already_received or watching_claim:
        if not (allow_same_boot or watching_claim):
            return refused
        if not watching_claim:
            record_reachable(target, probe_started_ns=probe_started_ns)
        return MacAttemptSameBoot(fence_state, MISSING_MAC_STATUS)
    channel = NativeMacVerdictChannel(relative, pending_start_key(identity))
    verdict = keyed_mac_verdict(status, channel)
    if isinstance(verdict, MalformedMacVerdict):
        return refused
    record_reachable(target, probe_started_ns=probe_started_ns)
    if current != boot:
        return MacAttemptRestarted(current, verdict, time.time())
    return MacAttemptSameBoot(fence_state, verdict)


def wait_for_mac_reconnect(controller: ProcessController, config: OffloadConfig, target: str,
                           outage: eligibility.MacOutageWindow
                           ) -> MacAttemptSameBoot | MacAttemptRestarted | MacReconnectIdentityUnavailable:
    last: MacAttemptSameBoot | MacReconnectIdentityUnavailable = MacReconnectIdentityUnavailable(no_reply=True)
    only_transport_failures = True
    while time.monotonic() < outage.deadline:
        reply = reconnect_mac_attempt(controller, config, target, outage.deadline)
        if isinstance(reply, MacAttemptRestarted):
            return reply
        if isinstance(reply, MacAttemptSameBoot):
            if reply.fence is not MacFenceState.RUNNING or reply.verdict != MISSING_MAC_STATUS:
                return reply
            only_transport_failures = False
        else:
            only_transport_failures = only_transport_failures and reply.no_reply
        last = reply
        remaining = outage.deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, eligibility.SERVER_ALIVE_INTERVAL_SECONDS))
    if isinstance(last, MacReconnectIdentityUnavailable):
        return MacReconnectIdentityUnavailable(no_reply=only_transport_failures)
    return last


def reconnect_after_mac_verdict(controller: ProcessController, config: OffloadConfig, target: str, *,
                                allow_same_boot: bool = False
                                ) -> MacAttemptSameBoot | MacAttemptRestarted | MacReconnectIdentityUnavailable:
    """Keep the verdict and claim until the Mac confirms its boot."""
    answer = reconnect_mac_attempt(controller, config, target, time.monotonic() + config.probe_timeout_s,
                                   verdict_already_received=True, allow_same_boot=allow_same_boot)
    if isinstance(answer, MacReconnectIdentityUnavailable) and answer.no_reply:
        print("mac_test: the Mac stays busy until it confirms its boot after the verdict",
              file=sys.stderr, flush=True)
        while isinstance(answer, MacReconnectIdentityUnavailable) and answer.no_reply:
            time.sleep(eligibility.SERVER_ALIVE_INTERVAL_SECONDS)
            answer = reconnect_mac_attempt(controller, config, target, time.monotonic() + config.probe_timeout_s,
                                           verdict_already_received=True, allow_same_boot=allow_same_boot)
    if isinstance(answer, MacReconnectIdentityUnavailable):
        controller.mac_verdict_probe_refused = True
        detail = answer.detail if isinstance(answer, MacReconnectProbeRefused) else "no restart proof"
        print(f"mac_test: the boot probe could not confirm a restart: {detail}", file=sys.stderr, flush=True)
    return answer


def remember_mac_restart(controller: ProcessController, restart: MacAttemptRestarted) -> None:
    """Keep the restart proof with the exact attempt during cleanup."""
    controller.mac_restart = restart
    identity, repository = controller.claim_identity, controller.mac_repository
    boot = controller.mac_attempt_boot
    if (not isinstance(identity, claim_state.ClaimIdentity)
            or not isinstance(repository, claim_state.MacRepositoryIdentity)
            or not isinstance(boot, claim_state.MacAttemptBoot)):
        return
    paths = claim_state.state_paths(controller.claim_target)
    path = paths.claims / repository.claim_file
    try:
        with claim_state.locked(paths.lock):
            record = claim_state.read_run(path)
            if (isinstance(record, claim_state.NoRun) or "remote_host" not in record
                    or claim_state.claim_identity(record) != identity or record["pid"] != os.getpid()):
                return
            origin = record.get("mac_watch_origin")
            if (origin is not None and origin["machine_id"] == boot.machine_id
                    and origin.get("boot_session_uuid") == boot.session_uuid):
                origin["restart_boot_session_uuid"] = restart.boot.session_uuid
                write_text_atomic(path, json.dumps(record, separators=(",", ":")) + "\n")
    except (OSError, claim_state.StateReadError) as error:
        print(f"mac_test: could not save the restart observation: {error}", file=sys.stderr, flush=True)


def settle_restarted_mac(controller: ProcessController, config: OffloadConfig,
                         request: OffloadRequest, repository: KnownRepository) -> LeftoverCheckResult:
    """Clear the old fence and folder only after checks for current users."""
    identity, restart = controller.claim_identity, controller.mac_restart
    if not isinstance(identity, claim_state.ClaimIdentity) or not isinstance(restart, MacAttemptRestarted):
        return LeftoverCheckFailed("the exact Mac attempt is unavailable")
    boot = restart.boot
    try:
        connection = eligibility.read_connection_settings(config.source)
    except (OSError, ValueError) as error:
        return LeftoverCheckFailed(f"cleanup settings unavailable: {error}")
    target, scope = request.target, controller.claim_scope_key
    relative = start_fence_relative(identity, target, scope_key=scope)
    checks = leftover_check_script(repository, target, request.slot, mode=LeftoverCheckMode.OBSERVE_RESTARTED_ATTEMPT,
                                   fence=relative.with_suffix(".lock"))
    command = start_fence_command(identity, target, settle=True, scope_key=scope,
        leftover_observation=(checks, connection.leftover_timeout_s, boot.machine_id), restart=restart)
    observed = read_leftovers(connection, config.host, command, target)
    if not isinstance(observed.result, LeftoversEnded):
        return observed.result
    key = pending_start_key(identity)
    lines = observed.output.splitlines()
    if (len(lines) != 4 or lines[0] != f"dispatch_mac_id={boot.machine_id}"
            or lines[1] not in (f"dispatch_start_settled={key}", f"dispatch_start_missing={key}")):
        return LeftoverCheckFailed("the restarted Mac did not confirm exact cleanup")
    controller.pending = SettledDispatchOperations()
    forget_settled_start(pending_start_path(target, identity, scope_key=scope))
    return observed.result


def report_leftover_check(result: LeftoverCheckResult, request: OffloadRequest) -> None:
    label = request.target or "Mac"
    if isinstance(result, LeftoversRemain):
        if not decline_already_shown("busy", request.last_decline):
            remaining = (f"{result.count} leftover processes of a lost run are still" if isinstance(result.count, int)
                         else "leftover process ownership remains unresolved")
            print(f"mac_test: {remaining} on the {label}; "
                  + "it stays busy until they end", file=sys.stderr, flush=True)
    elif isinstance(result, LeftoverCheckFailed):
        if not decline_already_shown("unreachable", request.last_decline):
            print("mac_test: could not confirm that a lost run's leftovers ended: "
                  + f"{result.reason}; the {label} stays busy", file=sys.stderr, flush=True)


def check_current_leftovers(
    config: OffloadConfig, host: str, repository: MirrorScope, target: str = "mac", slot: int = 1,
    *, saved_folder: SavedOffloadFolder | NoFixedOffloadFolder = NO_FIXED_OFFLOAD_FOLDER,
    fence_setup: str = "", observe: bool = False,
) -> LeftoverCheckResult:
    """Read the current connection settings before checking retained work."""
    try:
        connection = eligibility.read_connection_settings(config.source)
    except (OSError, ValueError) as error:
        return LeftoverCheckFailed(f"cleanup settings unavailable: {error}")
    if observe:
        return check_leftovers(connection, host, repository, target, slot, saved_folder=saved_folder,
                               fence_setup=fence_setup, observe=True)
    if isinstance(saved_folder, NoFixedOffloadFolder) and not fence_setup:
        return check_leftovers(connection, host, repository, target, slot)
    return check_leftovers(connection, host, repository, target, slot, saved_folder=saved_folder, fence_setup=fence_setup)


def check_finished_fixed_offload(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                                 repository: KnownRepository) -> LeftoverCheckResult:
    """Check for work when a verdict arrives without a complete cleanup stream."""
    identity = controller.claim_identity
    if not isinstance(identity, claim_state.ClaimIdentity):
        return LeftoverCheckFailed("the exact start identity is unavailable")
    try:
        connection = eligibility.read_connection_settings(config.source)
    except (OSError, ValueError) as error:
        return LeftoverCheckFailed(f"cleanup settings unavailable: {error}")
    setup = dispatch_fence_setup(identity, request.target, controller.claim_scope_key,
                                 fence_wait=CommandTimeLimit(connection.leftover_timeout_s))
    checks = leftover_check_script(repository, request.target, request.slot, mode=LeftoverCheckMode.OBSERVE)
    return read_leftovers(connection, config.host, setup + checks, request.target).result


def check_taken_over_claim(
    controller: ProcessController, config: OffloadConfig, claim: TakenOverMacClaim | TakeoverHostUnreadable,
    repository: eligibility.RepositoryIdentity,
    target: str = "mac",
) -> LeftoverCheckResult:
    if isinstance(claim, TakenOverMacClaim):
        if eligibility.configured_ssh_target(target or "mac").platform == "macos":
            scope = mac_cleanup_scope(controller.mac_repository)
        elif isinstance(repository, KnownRepository):
            scope = repository
        else:
            return LeftoverCheckFailed("the kept claim's repository is unavailable")
        if isinstance(controller.pending, PendingStartOperation):
            return settle_pending_start(controller, config, claim.host, scope, target, claim.slot).leftovers
        identity = controller.claim_identity
        saved_folder = (fixed_folder_record(identity, target, controller.claim_scope_key)
                        if isinstance(identity, claim_state.ClaimIdentity) else NO_FIXED_OFFLOAD_FOLDER)
        return check_current_leftovers(config, claim.host, scope, target, claim.slot, saved_folder=saved_folder)
    return LeftoverCheckFailed("the kept claim's host could not be read")


def mac_cleanup_scope(saved: claim_state.SavedMacRepository) -> MirrorScope:
    if isinstance(saved, claim_state.MacMirrorIdentity):
        return KnownRepository(saved.mirror_name, saved.key)
    return ALL_MIRRORS


@contextmanager
def mac_cleanup_lease(saved: claim_state.SavedMacRepository,
                      host: str, _target: str, *, mirror_root: MacMirrorRoot | None = None) -> Generator[None, None, None]:
    """Protect the saved mirror or all mirrors on the recorded host during cleanup."""
    from scripts.copies import copies

    scope = mac_cleanup_scope(saved)
    lease = (copies.remote_host_lease(host, exclusive=True) if isinstance(scope, AllMirrors) else
             copies.remote_lease(copies.RemoteMirror("", copies.SelectedRepository(scope.name), host,
                 f"{(mirror_root if mirror_root is not None else mac_mirror_root()).relative}/{scope.name}", "")))
    with lease:
        yield


def claim_for_run(
    controller: ProcessController, config: OffloadConfig, request: OffloadRequest, repository: eligibility.RepositoryIdentity,
    *,
    retire_wait: bool = False,
    mac_repository: claim_state.MacRepositoryIdentity | claim_state.NoSavedMacRepository = claim_state.NO_SAVED_MAC_REPOSITORY,
) -> MacClaimAnswer:
    attempt = LocalClaimAttempt()
    controller.placement = request.placement
    controller.claim_settings = config.source
    controller.claim_target = request.target
    controller.claim_scope_key = "run"
    controller.mac_repository = claim_state.NO_SAVED_MAC_REPOSITORY
    controller.claim_identity = claim_state.NO_CLAIM_IDENTITY
    controller.mac_attempt_boot = claim_state.MacAttemptBootUnavailable()
    controller.mac_restart = claim_state.MAC_RESTART_NOT_CONFIRMED
    controller.mac_verdict_probe_refused = False
    controller.expected_claim = claim_state.NO_CLAIM_IDENTITY
    if isinstance(request.admission, MacClaimFromWait) and not retire_wait:
        controller.expected_claim = request.admission.identity
    elif isinstance(request.placement, AssignedOffloadRequest):
        assigned = request.placement.assignment
        controller.expected_claim = claim_state.ClaimIdentity(execution_identity.assigned_claim_id(assigned.episode, assigned.attempt),
                                                              assigned.episode, assigned.attempt)
    if isinstance(request.placement, AssignedOffloadRequest) and isinstance(controller.expected_claim, claim_state.ClaimIdentity):
        assigned = request.placement.assignment
        identity = controller.expected_claim
        controller.attempt_evidence.provider = placement.ProviderClaimReference(
            assigned.destination.provider, assigned.destination.target, assigned.destination.scope,
            identity.claim_id, identity.episode, identity.attempt)
    try:
        controller.complete_claim(claim_arguments(request, config, retire_wait=retire_wait,
                                                  mac_repository=mac_repository), attempt)
        if isinstance(controller.claim_identity, claim_state.ClaimIdentity):
            if pending_start_path(request.target, controller.claim_identity, scope_key=controller.claim_scope_key).exists():
                controller.pending = PendingStartOperation()
        if isinstance(request.placement, AssignedOffloadRequest) and isinstance(controller.claim_identity, claim_state.ClaimIdentity):
            assigned = request.placement.assignment
            identity = controller.claim_identity
            controller.attempt_evidence.provider = placement.ProviderClaimReference(
                assigned.destination.provider, assigned.destination.target, assigned.destination.scope,
                identity.claim_id, identity.episode, identity.attempt)
        if isinstance(attempt.interruption, OffloadInterrupted):
            raise attempt.interruption
        return attempt.answer
    except OffloadInterrupted:
        claim = attempt.answer
        if isinstance(claim, FreshMacClaim):
            _ = release_claim(controller, request.target)
        # A retained Mac claim can be recovered under its cleanup lease.
        elif (isinstance(claim, (TakenOverMacClaim, TakeoverHostUnreadable))
              and not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(request.target or "mac").platform)):
            checked = check_taken_over_claim(controller, config, claim, repository, request.target)
            report_leftover_check(checked, request)
            if isinstance(checked, LeftoversEnded):
                _ = release_claim(controller, request.target)
        raise


def observe_cleanup(evidence: AttemptEvidence, checked: LeftoverCheckResult) -> None:
    evidence.evidence_at = time.time()
    evidence.cleanup = "confirmed" if isinstance(checked, LeftoversEnded) else "unconfirmed"
    evidence.unresolved_count = (0 if isinstance(checked, LeftoversEnded) else checked.count
                                 if isinstance(checked, LeftoversRemain) else UnresolvedLeftoverCount())


def claimed_run(
    controller: ProcessController,
    config: OffloadConfig | hana_placement.HanaControlTransport,
    request: OffloadRequest,
    repository: KnownRepository,
    started: float,
) -> MacOffloadResult:
    from scripts.aws_target.hana_placement import HanaControlTransport

    if isinstance(config, HanaControlTransport):
        with ExitStack() as staging:
            return hana_claimed_run(controller, config, request, repository, started, staging=staging)
    from scripts.copies import copies

    release_allowed = True
    recovered_pending = False
    evidence = controller.attempt_evidence
    evidence.slot = request.slot
    evidence.cleanup = "unconfirmed"
    evidence.unresolved_count = UnresolvedLeftoverCount()
    evidence.evidence_at = 0.0
    identity = controller.claim_identity
    fixed_folder = isinstance(offload_fixed_folder.get(), HeldOffloadFolder)
    fence_setup = (dispatch_fence_setup(identity, request.target, controller.claim_scope_key)
                   if fixed_folder and isinstance(identity, claim_state.ClaimIdentity) else "")
    post_fetch_cleanup = isinstance(request.fetch, FetchFolder)
    post_fetch_started = False

    def check_leftovers_for_run(settings: OffloadConfig, *, observe: bool = False) -> LeftoverCheckResult:
        if isinstance(identity, claim_state.ClaimIdentity):
            observe = observe or mirror_observation_required(
                pending_start_path(request.target, identity, scope_key=controller.claim_scope_key))
        if observe:
            return check_current_leftovers(settings, settings.host, repository, request.target, request.slot,
                                           fence_setup=fence_setup, observe=True)
        if not fence_setup:
            return check_current_leftovers(settings, settings.host, repository, request.target, request.slot)
        return check_current_leftovers(settings, settings.host, repository, request.target, request.slot,
                                       fence_setup=fence_setup)

    try:
        copies.precheck_copy_owner(request.owner)
        probe = probe_mac(controller, config, repository, request.target, request.slot)
        if isinstance(probe, (UnavailableProbe, UnresolvedSlotStartup)):
            write_backoff(time.time() + config.unreachable_backoff_s, request.target)
            return declined("unreachable", started)
        disk = ensure_mac_disk_floor(controller, config, repository, probe, request.target, request.slot)
        if isinstance(disk, SweepFailed):
            return DeclinedMacRun("disk", elapsed_seconds(started), disk.cause)
        if isinstance(disk, SweepShort):
            return declined("disk", started)
        controller.keep_mirror_observation()
        copy_started = time.monotonic()
        copied = copy_tree_with_key(controller, config, request, repository)
        if isinstance(copied, TreeCopyFailed):
            if isinstance(copied.refusal, MirrorBusyRefusal):
                if fixed_folder and _mirror_process_holder(copied.refusal.holder):
                    controller.fixed_clearance = FixedOffloadClearance.LAUNCH_REFUSED
                write_mirror_busy(config, repository.name, request.target)
                return BusyMacDecline(copied.refusal.holder, elapsed_seconds(started))
            if (fixed_folder and controller.copy_link_interrupted
                    and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
                outage = eligibility.mac_outage_window(config.unreachable_wait_s, time.time(), time.monotonic())
                answer = wait_for_mac_reconnect(controller, config, request.target, outage)
                if isinstance(answer, MacReconnectIdentityUnavailable):
                    release_allowed = False
                    return MacRecoveryPending(UnreadableMacHolder(), elapsed_seconds(started))
                if isinstance(answer, MacAttemptRestarted):
                    remember_mac_restart(controller, answer)
                    release_allowed = False
                    return MacRunRestarted(elapsed_seconds(started), observed_at=answer.observed_at)
            return DeclinedMacRun("copy", elapsed_seconds(started), copied.detail)
        copy_seconds = elapsed_seconds(copy_started)
        copies.precheck_copy_owner(request.owner)
        identity = controller.claim_identity
        native_verdict = (NativeMacVerdictChannel(
            start_fence_relative(identity, request.target, scope_key=controller.claim_scope_key),
            pending_start_key(identity)) if isinstance(identity, claim_state.ClaimIdentity) else None)
        controller.native_verdict = native_verdict
        try:
            history_key = evidence.repository_key
            step_command = remote_test_command(config, request, repository, copied.tree_key,
                history_key=history_key if isinstance(history_key, str) else store.UNKNOWN_IDENTITY,
                native_verdict=native_verdict, fetch_prepared_by_mirror=True)
        except ValueError as error:
            evidence.execution = execution_identity.ExecutionNotStarted()
            return DeclinedMacRun("state", elapsed_seconds(started), str(error))
        eligibility.mirror_busy_path(repository.name, request.target).unlink(missing_ok=True)
        running = (
            f"running a copy on the Mac while natedev compiles (host {probe.hostname})"
            if request.copy
            else f"running on the Mac (macOS, host {probe.hostname})"
        )
        print(f"mac_test: {running}; tree copied in {copy_seconds:.1f} s", flush=True)
        routed_mac_command = isinstance(request.placement, AssignedOffloadRequest)
        if isinstance(request.placement, AssignedOffloadRequest):
            from scripts.build_queue import admission_client, admission_protocol as wire

            assignment = request.placement.assignment
            source = assignment.source_key
            if isinstance(source, execution_identity.SourceKeyKnown) and (
                    not isinstance(copied.tree_key, KnownTreeKey) or copied.tree_key.value != source.key):
                release_allowed = True
                return DeclinedMacRun("source_changed", elapsed_seconds(started), "the copied source differs from the assignment")
            identity = controller.claim_identity
            start = process_identity.process_start(os.getpid())
            if not isinstance(identity, claim_state.ClaimIdentity) or not isinstance(start, process_identity.Started):
                return declined("state", started)
            reference = placement.ProviderClaimReference(assignment.destination.provider,
                assignment.destination.target, assignment.destination.scope,
                identity.claim_id, identity.episode, identity.attempt)
            holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), start.start)
            while True:
                try:
                    permission = admission_client.consume_permission(wire.ConsumePermission(
                        uuid.uuid4().hex, assignment, reference, holder))
                except wire.AdmissionUnavailable as error:
                    print(f"mac_test: no launch permission from the queue: {error.reason}", file=sys.stderr, flush=True)
                    break
                if isinstance(permission, wire.FirstAuthorization):
                    evidence.launch_authorized = True
                    break
                if isinstance(permission.permission, placement.PermissionConsumed):
                    break
                if isinstance(permission.permission, placement.NoLaunchPermission) and permission.reason == "off":
                    return declined("off", started)
                if (not isinstance(permission.state, placement.CurrentAssignment)
                        or not isinstance(permission.permission, placement.PermissionAvailable)):
                    return declined("state", started)
                from scripts.build_queue import admission_records as records

                time.sleep(records.read_memory_config().waiting_pass_seconds)
            if not evidence.launch_authorized:
                if fixed_folder:
                    release_allowed = False
                    detail = "launch authorization has no confirmed reply"
                    evidence.execution = execution_identity.ExecutionEvidenceUnavailable(detail, time.time())
                    return MacCleanupUnconfirmed(elapsed_seconds(started), detail)
                evidence.execution = execution_identity.ExecutionNotStarted()
                released = release_claim(controller, request.target,
                                         deadline=CommandTimeLimit(config.leftover_timeout_s))
                release_allowed = isinstance(released, ClaimReleaseConfirmed)
                if release_allowed:
                    return declined("state", started)
                return MacCleanupUnconfirmed(elapsed_seconds(started), "launch authorization has no confirmed reply")
        release_allowed = False
        identity = controller.claim_identity
        mirror = request_remote_folder(config, request, repository)
        if isinstance(request.fetch, FetchFolder):
            command = copies.remote_use_command(mirror, step_command, clear_fetch=request.fetch.value)
        else:
            command = copies.remote_use_command(mirror, step_command)
        controller.mirror_launch_refusal_key = uuid.uuid4().hex
        command = floor_claims.mirror_refusal_command(command, controller.mirror_launch_refusal_key)
        command = after_mac_floor_group(mirror.path, command)
        if isinstance(boot := controller.mac_attempt_boot, claim_state.MacAttemptBoot):
            command = ('test "$(sysctl -n kern.bootsessionuuid | tr A-F a-f)" = '
                       + shlex.quote(boot.session_uuid) + " || exit 75\n" + command)
        if isinstance(identity, claim_state.ClaimIdentity):
            command = fenced_start_command(identity, request.target, command, scope_key=controller.claim_scope_key,
                                           retain_fence=fixed_folder or post_fetch_cleanup)
        arguments = [*ssh_prefix(config), f"(\n{command}\n) 2>&1"]
        try:
            remote_status = (controller.stream_mac_run(arguments, CleanupAfterVerdict(after_verdict_seconds(config, request)))
                             if routed_mac_command else controller.stream_mac_run(arguments))
        finally:
            controller.mirror_launch_refusal_key = ""
        stream_ended = (not isinstance(remote_status, (MacSshDisconnected, MacSshLocalError, MalformedMacVerdict))
                        and not (isinstance(remote_status, MissingMacStatus)
                                 and isinstance(remote_status.cleanup, CleanupStreamTimedOut)))
        reconnected: MacAttemptSameBoot | MacAttemptRestarted | MacReconnectIdentityUnavailable
        if isinstance(remote_status, MacSshDisconnected):
            outage = eligibility.mac_outage_window(config.unreachable_wait_s, remote_status.observed_at,
                                                   remote_status.observed_monotonic,
                                                   keepalive_expired=remote_status.keepalive_expired)
            reconnected = wait_for_mac_reconnect(controller, config, request.target, outage)
            if isinstance(reconnected, MacReconnectIdentityUnavailable) and reconnected.no_reply:
                detail = "could not save the lost Mac fence"
                try:
                    if save_lost_native_fence(controller, request.target):
                        return MacRunOutage(elapsed_seconds(started), outage_since=outage.outage_since)
                except (OSError, ValueError) as error:
                    detail += f": {error}"
                return MacCleanupUnconfirmed(elapsed_seconds(started), detail)
            if isinstance(reconnected, MacReconnectIdentityUnavailable):
                return MacRecoveryPending(UnreadableMacHolder(), elapsed_seconds(started))
            if isinstance(reconnected, MacAttemptSameBoot):
                remote_status = reconnected.verdict
                recovered_pending = reconnected.fence is not MacFenceState.MISSING
                if reconnected.fence is MacFenceState.RUNNING and remote_status == MISSING_MAC_STATUS:
                    return LostMacRun(elapsed_seconds(started), "remote startup has no acknowledgement")
                if not recovered_pending and isinstance(identity, claim_state.ClaimIdentity):
                    controller.pending = SettledDispatchOperations()
                    forget_settled_start(pending_start_path(request.target, identity, scope_key=controller.claim_scope_key))
        elif (isinstance(remote_status, (ReportedMacStatus, MacNextestSetupFailed))
                and isinstance(remote_status.cleanup, (CleanupUnconfirmed, CleanupStreamTimedOut))
                and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
            reconnected = reconnect_after_mac_verdict(controller, config, request.target)
        elif (type(remote_status) is MissingMacStatus and isinstance(remote_status.cleanup, CleanupUnconfirmed)
                and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
            reconnected = reconnect_mac_attempt(controller, config, request.target, time.monotonic() + config.probe_timeout_s)
            if isinstance(reconnected, MacReconnectIdentityUnavailable):
                return MacRecoveryPending(UnreadableMacHolder(), elapsed_seconds(started))
        else:
            reconnected = MacReconnectIdentityUnavailable()
        if isinstance(reconnected, MacAttemptRestarted):
            remember_mac_restart(controller, reconnected)
            if not isinstance(remote_status, (ReportedMacStatus, MacNextestSetupFailed)):
                remote_status = reconnected.verdict
            recovered_pending = True
            if isinstance(remote_status, MissingMacStatus):
                return MacRunRestarted(elapsed_seconds(started), observed_at=reconnected.observed_at)
        elif (stream_ended and isinstance(identity, claim_state.ClaimIdentity)
              and isinstance(controller.mirror_launch_refusal, NoMirrorBusyRefusal)):
            path = pending_start_path(request.target, identity, scope_key=controller.claim_scope_key)
            # A failed write can leave the stricter observation rule in place.
            with suppress(OSError):
                write_text_atomic(path, pending_start_key(identity))
        if (isinstance(remote_status, (MalformedMacVerdict, MacSshLocalError))
                or isinstance(remote_status, MissingMacStatus) and isinstance(remote_status.cleanup, CleanupStreamTimedOut)):
            return MacCleanupUnconfirmed(elapsed_seconds(started), remote_status.detail)
        if isinstance(remote_status, MirrorBusyRefusal):
            # The launcher ended before it could start work in this checkout.
            controller.pending = SettledDispatchOperations()
            if fixed_folder:
                controller.fixed_clearance = FixedOffloadClearance.LAUNCH_REFUSED
            evidence.execution = execution_identity.ExecutionNotStarted()
            observe_cleanup(evidence, LeftoversEnded())
            release_allowed = True
            write_mirror_busy(config, repository.name, request.target)
            return BusyMacDecline(remote_status.holder, elapsed_seconds(started))
        if not isinstance(remote_status, (ReportedMacStatus, MacNextestSetupFailed)):
            # A legacy diagnostic cannot identify any process as ours.
            observe_only = not isinstance(controller.mirror_launch_refusal, NoMirrorBusyRefusal)
            if isinstance(controller.pending, PendingStartOperation):
                settlement = settle_pending_start(controller, config, config.host, repository, request.target, request.slot,
                                                  observe=observe_only)
                if isinstance(settlement, StartUnsettled):
                    observe_cleanup(evidence, settlement.leftovers)
                    evidence.cleanup = "unconfirmed"
                    report_leftover_check(settlement.leftovers, request)
                    return LostMacRun(elapsed_seconds(started), "remote startup has no acknowledgement")
                checked = settlement.leftovers
            elif not isinstance(controller.pending, SettledDispatchOperations):
                return LostMacRun(elapsed_seconds(started), "remote startup has no acknowledgement")
            else:
                checked = check_leftovers_for_run(config, observe=observe_only)
            release_allowed = isinstance(checked, LeftoversEnded)
            observe_cleanup(evidence, checked)
            report_leftover_check(checked, request)
            if release_allowed and isinstance(remote_status, LegacyMirrorBusyRefusal):
                write_mirror_busy(config, repository.name, request.target)
                return BusyMacDecline(UnreadableMacHolder(), elapsed_seconds(started))
            detail = (remote_status.detail if isinstance(remote_status, MissingMacStatus)
                      else "runner sent no final status")
            return LostMacRun(elapsed_seconds(started), detail)
        eligibility.linux_version_decline_path(request.target, repository.name).unlink(missing_ok=True)
        setup_failed = isinstance(remote_status, MacNextestSetupFailed)
        fetch_fence = fence_setup
        if not fetch_fence and post_fetch_cleanup and isinstance(identity, claim_state.ClaimIdentity):
            fetch_fence = dispatch_fence_setup(identity, request.target, controller.claim_scope_key)
        if fetch_fence:
            fetch_fence += INHERIT_DISPATCH_FENCE
        fetched = (fetch_folder(controller, config, request, repository, fence_setup=fetch_fence)
                   if isinstance(controller.mac_restart, MacRestartNotConfirmed) and not setup_failed
                   and not controller.mac_verdict_probe_refused
                   and isinstance(request.fetch, FetchFolder) else FetchNotRun())
        if (isinstance(fetched, FetchFailed) and fixed_folder
                and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
            answer = reconnect_after_mac_verdict(controller, config, request.target,
                                                 allow_same_boot=isinstance(fetched, FetchDestinationOccupied))
            if isinstance(answer, MacAttemptRestarted):
                remember_mac_restart(controller, answer)
                recovered_pending = True
        if (not recovered_pending and not controller.mac_verdict_probe_refused
                and post_fetch_cleanup and isinstance(remote_status, ReportedMacStatus)
                and not isinstance(remote_status.cleanup, CleanupStreamTimedOut)):
            verdict = f"mac_exit={remote_status.status}"
            report = [native_verdict.prefix + verdict, verdict] if native_verdict is not None else [verdict]
            status_command = shlex.join(["printf", "%s\\n", *report])
            cleanup_command = copies.remote_use_command(
                mirror, status_command + "; " + remote_cleanup_command(config, request, repository))
            # This launch can refuse or lose its reply after the tests have ended.
            post_fetch_started = True
            controller.keep_mirror_observation()
            controller.mirror_launch_refusal_key = uuid.uuid4().hex
            cleanup_command = floor_claims.mirror_refusal_command(cleanup_command, controller.mirror_launch_refusal_key)
            cleanup_command = after_mac_floor_group(mirror.path, cleanup_command)
            if isinstance(identity, claim_state.ClaimIdentity):
                cleanup_command = fenced_start_command(identity, request.target, cleanup_command,
                    scope_key=controller.claim_scope_key, retain_fence=fixed_folder)
            arguments = [*ssh_prefix(config), f"(\n{cleanup_command}\n) 2>&1"]
            try:
                cleanup = (controller.stream_mac_run(arguments,
                                                     CleanupOnly(config.leftover_timeout_s + mac_cleanup_seconds(config)))
                           if routed_mac_command else controller.stream_mac_run(arguments))
            finally:
                controller.mirror_launch_refusal_key = ""
            remote_status = replace(remote_status, cleanup=(
                cleanup.cleanup if isinstance(cleanup, (ReportedMacStatus, MissingMacStatus)) else CleanupUnconfirmed()))
            if (isinstance(remote_status.cleanup, (CleanupUnconfirmed, CleanupStreamTimedOut))
                    and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
                answer = reconnect_after_mac_verdict(controller, config, request.target)
                if isinstance(answer, MacAttemptRestarted):
                    remember_mac_restart(controller, answer)
        evidence.completion = "confirmed"
        output = mirror_target(repository, request.target, request.slot)
        report_cleanup(remote_status.cleanup, request.target,
                       path=output if Path(output).is_absolute() else f"~/{output}",
                       free_floor_gib=config.free_floor_gib)
        if isinstance(controller.mac_restart, MacAttemptRestarted) or controller.mac_verdict_probe_refused:
            release_allowed = False
        elif isinstance(remote_status.cleanup, CleanupStreamTimedOut):
            release_allowed = False
        elif fixed_folder and (recovered_pending or isinstance(remote_status.cleanup, CleanupUnconfirmed)):
            checked = check_finished_fixed_offload(controller, config, request, repository)
            release_allowed = isinstance(checked, LeftoversEnded)
            if release_allowed:
                controller.pending = SettledDispatchOperations()
            observe_cleanup(evidence, checked)
            report_leftover_check(checked, request)
        elif recovered_pending:
            release_allowed = False
        elif (post_fetch_cleanup and not fixed_folder and isinstance(identity, claim_state.ClaimIdentity)
                and pending_start_path(request.target, identity, scope_key=controller.claim_scope_key).exists()
                and (setup_failed or isinstance(remote_status.cleanup, CleanupUnconfirmed))):
            settlement = settle_pending_start(controller, config, config.host, repository, request.target, request.slot,
                                              observe=post_fetch_started)
            release_allowed = isinstance(settlement, StartSettled)
            observe_cleanup(evidence, settlement.leftovers)
            report_leftover_check(settlement.leftovers, request)
        elif isinstance(remote_status.cleanup, CleanupUnconfirmed):
            checked = check_leftovers_for_run(config, observe=post_fetch_started)
            release_allowed = isinstance(checked, LeftoversEnded)
            observe_cleanup(evidence, checked)
            report_leftover_check(checked, request)
        else:
            release_allowed = True
        seconds = elapsed_seconds(started)
        if isinstance(remote_status, MacNextestSetupFailed):
            evidence.execution = execution_identity.ExecutionNotStarted()
            if fixed_folder:
                return MacSetupFailurePendingCleanup(seconds)
            if routed_mac_command and not release_allowed:
                # A retry would run beside the Mac claim that this run still holds.
                return MacCleanupUnconfirmed(seconds, "nextest setup failed and its cleanup did not end")
            return declined("state", started)
        if remote_status.status == 0:
            fixed = (return_fix(controller, config, request, repository, copied.tree_key)
                     if not recovered_pending and not controller.mac_verdict_probe_refused
                     and request.verb == "mend-fix" else FIX_NOT_RUN)
            return PassedOnMac(seconds, fetched, remote_status.build_target_directory, fixed)
        if remote_status.status == 4 and request.verb == "nextest":
            return NoTestMatchedOnMac(seconds, fetched)
        return FailedOnMac(remote_status.status, seconds, fetched)
    except OffloadInterrupted:
        controller.stop()
        if not release_allowed and isinstance(controller.mirror_launch_refusal, NoMirrorBusyRefusal):
            if post_fetch_cleanup and not fixed_folder:
                settlement = settle_pending_start(controller, config, config.host, repository, request.target, request.slot,
                                                  observe=post_fetch_started)
                release_allowed = isinstance(settlement, StartSettled)
                observe_cleanup(evidence, settlement.leftovers)
                report_leftover_check(settlement.leftovers, request)
            elif isinstance(controller.pending, SettledDispatchOperations):
                checked = check_leftovers_for_run(config, observe=post_fetch_started)
                release_allowed = isinstance(checked, LeftoversEnded)
                observe_cleanup(evidence, checked)
                report_leftover_check(checked, request)
        raise
    finally:
        controller.mirror_launch_refusal = NO_MIRROR_BUSY_REFUSAL
        if not evidence.evidence_at:
            evidence.evidence_at = time.time()
        if release_allowed:
            if fixed_folder:
                if controller.fixed_clearance is FixedOffloadClearance.PENDING:
                    controller.fixed_clearance = FixedOffloadClearance.PERMITTED
            else:
                _ = finish_offload_claim(controller, request.target)


def finish_offload_claim(controller: ProcessController, target: str, *,
                         deadline: CommandTimeLimit | NoCommandTimeLimit = NO_COMMAND_TIME_LIMIT
                         ) -> ClaimReleaseConfirmed | ClaimReleaseUnconfirmed:
    """Return a settled claim after any fixed folder holder closes."""
    if not isinstance(controller.pending, SettledDispatchOperations):
        return ClaimReleaseUnconfirmed("a claim or start operation remains pending")
    released: ClaimReleaseConfirmed | ClaimReleaseUnconfirmed = ClaimReleaseConfirmed()
    if isinstance(controller.claim_identity, claim_state.ClaimIdentity):
        released = (release_claim(controller, target, deadline=deadline) if isinstance(deadline, CommandTimeLimit)
                    else release_claim(controller, target))
    return released


def hana_source_key(source_root: Path) -> execution_identity.SourceIdentity:
    """Read the caller's current source without installing a remote snapshot."""
    key = read_tree_key(source_root)
    return (execution_identity.SourceKeyKnown(key.value) if isinstance(key, KnownTreeKey)
            else execution_identity.SourceKeyUnavailable('The caller source key is unavailable'))


class NoHanaReceiverObservation:
    """The receiver has supplied no observation since the last publication."""


class MeasuredHanaObjects:
    """Measure application bytes without changing execution or spending authority."""
    def __init__(self, objects: hana_execution.ExecutionObjects, traffic: transfer_bytes.TransferLedger):
        self.objects: hana_execution.ExecutionObjects = objects
        self.traffic: transfer_bytes.TransferLedger = traffic
        self.receiver_observation: hana_protocol.HanaExecutionObservation | NoHanaReceiverObservation = (
            NoHanaReceiverObservation())

    def boot_control_deadline(self, key: hana_result.HanaAttemptKey) -> int:
        return self.objects.boot_control_deadline(key)

    def execution_access(self, key: hana_result.HanaAttemptKey) -> hana_protocol.HanaExecutionAccess:
        return self.objects.execution_access(key)

    def publish_execution(self, content: bytes) -> None:
        self.receiver_observation = NoHanaReceiverObservation()
        row: transfer_bytes.TransferBytes = {'operation': 'hana-control-put', 'sent_bytes': len(content),
            'received_bytes': 0, 'complete': False}
        self.traffic.transfers.append(row)
        self.objects.publish_execution(content)
        row['complete'] = True

    def observe_execution(self, key: hana_result.HanaAttemptKey, *,
                          timeout_s: float | None = None) -> hana_protocol.HanaExecutionObservation:
        from scripts.aws_target.hana_protocol import encode_observation

        row: transfer_bytes.TransferBytes = {'operation': 'hana-observation-get', 'sent_bytes': 0,
            'received_bytes': 0, 'complete': False}
        self.traffic.transfers.append(row)
        observation = self.objects.observe_execution(key, timeout_s=timeout_s)
        row.update(received_bytes=len(encode_observation(observation)), complete=True)
        self.receiver_observation = observation
        return observation

    def execution_result(self, key: hana_result.HanaAttemptKey) -> bytes:
        row: transfer_bytes.TransferBytes = {'operation': 'hana-result-get', 'sent_bytes': 0,
            'received_bytes': 0, 'complete': False}
        self.traffic.transfers.append(row)
        content = self.objects.execution_result(key)
        row.update(received_bytes=len(content), complete=True)
        return content


class MeasuredHanaSource:
    """Measure the immutable source body offered to the scoped source store."""
    def __init__(self, objects: hana_transport.SourceObjects, traffic: transfer_bytes.TransferLedger):
        self.objects: hana_transport.SourceObjects = objects
        self.traffic: transfer_bytes.TransferLedger = traffic

    def put_if_absent(self, sha256: str, source: Path) -> None:
        row: transfer_bytes.TransferBytes = {'operation': 'hana-source-put', 'sent_bytes': source.stat().st_size,
            'received_bytes': 0, 'complete': False}
        self.traffic.transfers.append(row)
        self.objects.put_if_absent(sha256, source)
        row['complete'] = True

    def signed_get(self, sha256: str) -> str:
        return self.objects.signed_get(sha256)


def run_hana_offload(controller: ProcessController, transport: hana_placement.HanaControlTransport,
                     request: OffloadRequest, started: float) -> MacOffloadResult:
    """Select Hana policy before any SSH probe, process scan, or mirror transfer."""
    from scripts.aws_target import hana_placement as hana
    from scripts.build_queue import admission_records, admission_wire

    repository = eligibility.repository_identity(request.repo_root)
    if not isinstance(repository, KnownRepository):
        return declined('repo', started)
    kind = request.kind or eligibility.verb_kind(request.verb)
    refusal_settings: records.RefusalSettings | records.NoRefusalSettings = admission_records.NoRefusalSettings()
    if isinstance(request.placement, AssignedOffloadRequest):
        try:
            # A settings edit between reads permits one retry if the new settings stay current.
            refusal_settings = admission_records.RefusalSettings(admission_wire.placement_configuration_digest(
                request.placement.assignment.destination.target, placement.ExplicitProviderSettings(transport.settings),
                targets=target_config.read_targets(selected=request.placement.assignment.destination.target,
                                                   purpose=target_config.RegistryRead.PLACEMENT),
                transport_for=target_config.read_execution_transport, read_bytes=Path.read_bytes))
        except (OSError, ValueError):
            pass
    policy = hana.fixed_policy(transport, str(request.repo_root), kind)
    if isinstance(policy, hana.HanaStepRefused):
        return DeclinedMacRun('off', elapsed_seconds(started), policy.reason, refusal_settings)
    command = ('cargo', request.verb, *request.nextest_words)
    step = hana.classify_command(request.verb, kind, command)
    if (isinstance(step, hana.HanaStepRefused) or request.copy or isinstance(request.fetch, FetchFolder)
            or not isinstance(request.source, RepositoryWorkingTree)):
        return declined('target does not permit this command', started)
    return claimed_run(controller, transport, request, repository, started)


def hana_claimed_run(controller: ProcessController, transport: hana_placement.HanaControlTransport,
                     request: OffloadRequest, repository: KnownRepository, started: float, *,
                     staging: ExitStack) -> MacOffloadResult:
    """Keep the checked remote waiter until exact command and lifecycle settlement."""
    from scripts.aws_target import hana_box as box, hana_execution as execution, hana_placement as hana
    from scripts.aws_target import hana_result, hana_transport
    from scripts.build_queue import admission_client
    from scripts.buildlog import record
    from scripts.copies import copies

    if not isinstance(request.placement, AssignedOffloadRequest):
        return declined('state', started)
    assignment = request.placement.assignment
    owner = process_identity.process_start(os.getpid())
    if not isinstance(owner, process_identity.Started):
        return declined('state', started)
    holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), owner.start)
    checked = hana.validate_assignment(assignment, holder)
    if isinstance(checked, hana.HanaClaimRefused) or checked != transport:
        return declined('state', started)
    lifecycle = hana.controller_for(transport)
    evidence = controller.attempt_evidence
    evidence.slot = request.slot
    evidence.cleanup = "unconfirmed"
    evidence.unresolved_count = UnresolvedLeftoverCount()
    evidence.evidence_at = 0.0
    objects = MeasuredHanaObjects(cast(execution.ExecutionObjects, cast(object, lifecycle.provider)), evidence.traffic)
    configuration = conf.read(transport.settings)
    controller.placement = request.placement

    def release() -> hana.HanaClaimRelease:
        return hana.release_assigned(assignment, holder, lifecycle)

    def remember_pending_refusal(reference: placement.ProviderClaimReference, reason: str
                                 ) -> execution_identity.HanaCommandAdmissionRefused | hana_protocol.NoCommandAdmissionRefusal:
        refusal = execution.read_claim_admission_refusal(lifecycle.directory, reference, require_release=False)
        if isinstance(refusal, execution_identity.HanaCommandAdmissionRefused):
            controller.pending = PendingHanaOperation(refusal, reason)
            evidence.provider = reference
            evidence.execution = execution_identity.ExecutionNotStarted()
        return refusal

    def close_prelaunch(reason: str) -> MacOffloadResult:
        staging.close()
        reference = placement.assigned_claim_reference(assignment)
        refusal = execution_identity.HanaCommandAdmissionRefused(' '.join(reason.splitlines()))
        closed = execution.settle_unpublished_claim(lifecycle.directory, reference, release_claim=release, reason=refusal)
        if isinstance(closed, execution.HanaAdmissionRefusalSettled):
            controller.hana_settlement = closed
            controller.pending = SettledDispatchOperations()
            evidence.provider = reference
            evidence.execution = closed.evidence
            return HanaCommandAdmissionRefused(closed.outcome.reason, elapsed_seconds(started))
        if isinstance(closed, execution.HanaSettlementPending):
            pending = remember_pending_refusal(reference, closed.reason)
            if isinstance(pending, execution_identity.HanaCommandAdmissionRefused):
                return HanaCommandAdmissionRefused(pending.reason, elapsed_seconds(started))
        return DeclinedMacRun('state', elapsed_seconds(started), refusal.reason)

    try:
        hana_transport.check_inputs(request.source_root, configuration)
    except (OSError, ValueError, RuntimeError, SyntaxError, TypeError, KeyError, subprocess.SubprocessError,
            copies.CopyError) as error:
        if not lifecycle.execution_bound(placement.assigned_claim_reference(assignment).claim_id):
            label = ('The Hana source capture failed'
                     if isinstance(error, subprocess.SubprocessError) or isinstance(error.__cause__, subprocess.SubprocessError)
                     else 'The Hana payload could not be prepared')
            reason = f'{label}: {error}'
            refusal = execution_identity.HanaCommandAdmissionRefused(' '.join(reason.splitlines()))
            controller.hana_settlement = execution.HanaAdmissionRefusalSettled(
                refusal, execution_identity.ExecutionNotStarted())
            evidence.execution = controller.hana_settlement.evidence
            return HanaCommandAdmissionRefused(refusal.reason, elapsed_seconds(started))

    controller.pending = PendingHanaOperation()
    claim = hana.claim_assigned(assignment, holder, lifecycle, worktree=str(request.repo_root))
    while isinstance(claim, hana.HanaClaimPending) and time.time() < claim.deadline:
        evidence.provider = claim.reference
        evidence.execution = execution_identity.ExecutionEvidenceUnavailable('The Hana lifecycle start remains pending', time.time())
        time.sleep(configuration.whole('control_poll_seconds'))
        claim = hana.claim_assigned(assignment, holder, lifecycle, worktree=str(request.repo_root))
    if isinstance(claim, (hana.HanaClaimPending, hana.HanaClaimRetained)):
        evidence.provider = claim.reference
        return close_prelaunch('The Hana startup wait ended before command dispatch')
    if isinstance(claim, hana.HanaClaimResourcesHeld):
        controller.pending = SettledDispatchOperations()
        controller.hana_settlement = execution.HanaAdmissionRefusalSettled(
            execution_identity.HanaCommandAdmissionRefused(box.HANA_CLAIM_BUSY), execution_identity.ExecutionNotStarted())
        return HanaCommandAdmissionRefused(box.HANA_CLAIM_BUSY, elapsed_seconds(started))
    if isinstance(claim, hana.HanaClaimRefused):
        return close_prelaunch(claim.reason)
    evidence.provider = claim.reserved.claim.reference
    command = ('cargo', request.verb, *request.nextest_words)
    features: list[str] = []
    for index, word in enumerate(request.nextest_words):
        if word.startswith('--features='):
            features.extend(word.removeprefix('--features=').replace(',', ' ').split())
        elif word == '--features' and index + 1 < len(request.nextest_words):
            features.extend(request.nextest_words[index + 1].replace(',', ' ').split())
    try:
        sender = hana_transport.SourceSender(MeasuredHanaSource(hana_transport.AwsSourceObjects(
            cast('hana_provider.AwsHanaProvider', lifecycle.provider), configuration,
            claim.generation.deployment, clock=time.time), evidence.traffic),
            lifecycle.directory / 'hana' / 'source', configuration)
        prepared = execution.prepare_execution(claim, sender, request.source_root, command,
            hana_result.LogicalStepLink(request.call_id, assignment.episode),
            current_source_key=lambda: hana_source_key(request.source_root), environment=dict(request.environment),
            staging=staging, features=tuple(dict.fromkeys(features)))
    except copies.SourceChangedDuringCapture as error:
        return close_prelaunch(str(error))
    except (OSError, ValueError, RuntimeError, SyntaxError, TypeError, KeyError, subprocess.SubprocessError,
            copies.CopyError) as error:
        label = ('The Hana source capture failed'
                 if isinstance(error, subprocess.SubprocessError) or isinstance(error.__cause__, subprocess.SubprocessError)
                 else 'The Hana payload could not be prepared')
        return close_prelaunch(f'{label}: {error}')
    if isinstance(prepared, (execution_identity.HanaCommandAdmissionRefused, execution.ExecutionPreparationRefused)):
        return close_prelaunch(prepared.reason)
    prepared, upload_source = prepared

    admission_refusal: execution_identity.HanaCommandAdmissionRefused | hana_protocol.NoCommandAdmissionRefusal = (
        hana_protocol.NoCommandAdmissionRefusal())

    def permission() -> box.CommandPermission | box.ClaimRefused:
        snapshot = lifecycle.inspect()
        if isinstance(snapshot, box.HanaResourcesHeld):
            return box.ClaimRefused(box.HANA_CLAIM_BUSY)
        if not isinstance(snapshot, hana.HanaLifecycleEvidence) or not isinstance(snapshot.permit, box.DeliveredPermit):
            return box.ClaimRefused('The Hana acknowledged permit is unavailable')
        return lifecycle.permission(prepared.key.claim_id, prepared.key.generation.boot_id, snapshot.permit.generation)

    cancelled = False
    reason = 'The Hana execution result is unavailable'
    accepted: hana_result.AcceptedHanaResult | hana_result.RejectedHanaResult = hana_result.RejectedHanaResult(reason)
    settlement: execution.HanaSettlement = execution.HanaSettlementPending(reason)
    remote_started_at = time.time()
    source_update_sent = False
    result_transfer_lost = False
    control_timeout = configuration.whole('aws_timeout_s')
    control_poll = configuration.whole('control_poll_seconds')
    result_timeout = configuration.whole('result_transfer_timeout_s')
    settlement_seconds = hana_protocol.fence_settlement_seconds(control_timeout, control_poll)
    short_window_reason = (f'HanaResultDownloadWindowExpired: The control window cannot fit a result download of '
                           + f'{result_timeout} s and {settlement_seconds} s for settlement')
    try:
        boot_deadline = objects.boot_control_deadline(prepared.key)
        deadline = time.monotonic() + min(configuration.whole('control_url_seconds'), boot_deadline - time.time())
    except (OSError, RuntimeError, ValueError):
        deadline = time.monotonic()
        short_window_reason = 'HanaResultDownloadWindowExpired: The Hana boot control deadline is unavailable'
    if (time.monotonic() + 2 * control_timeout + settlement_seconds >= deadline
            and not execution.execution_path(lifecycle.directory, prepared.key.claim_id).exists()):
        return close_prelaunch(short_window_reason)
    unpublished_refusal = False
    try:
        try:
            state = execution.dispatch_execution(lifecycle.directory, prepared, claim, objects,
                upload_source=upload_source, consume=admission_client.consume_permission,
                current_permission=permission, current_source_key=lambda: hana_source_key(request.source_root))
        finally:
            staging.close()
        if isinstance(state, execution_identity.HanaCommandAdmissionRefused):
            if not execution.execution_path(lifecycle.directory, prepared.key.claim_id).exists():
                unpublished_refusal = True
                return close_prelaunch(state.reason)
            admission_refusal = state
        else:
            evidence.execution = state.evidence
        if isinstance(state, (execution.DispatchFenced, execution.DispatchSettled)):
            accepted = execution.replay_accepted_result(lifecycle.directory, prepared)
        with cancellation.deferred_stops():
            while (not isinstance(state, (execution.DispatchFenced, execution.DispatchSettled,
                                         execution_identity.HanaCommandAdmissionRefused))
                    and execution.dispatch_publication_attempted(lifecycle.directory, prepared)):
                cancellation.check()
                evidence.launch_authorized = True
                if time.monotonic() + control_timeout + settlement_seconds >= deadline:
                    reason = short_window_reason
                    result_transfer_lost = True
                    break
                evidence.execution = cancellation.interruptible(partial(
                    execution.observe_execution, lifecycle.directory, prepared, objects))
                observation = cancellation.interruptible(partial(
                    execution.read_dispatch_observation, lifecycle.directory, prepared))
                if (isinstance(observation, hana_protocol.HanaExecutionObservation)
                        and isinstance(hana_protocol.command_admission_refusal(observation),
                                       execution_identity.HanaCommandAdmissionRefused)):
                    break
                if isinstance(observation, hana_protocol.HanaCommandObservation) and observation.terminated and observation.lease_free:
                    if (observation.accepted and not observation.fenced
                            and isinstance(observation.evidence, execution_identity.ExecutionEvidenceUnavailable)
                            and observation.evidence.reason.startswith((
                                hana_result.RESULT_UPLOAD_TIMEOUT + ': ', hana_result.RESULT_UPLOAD_FAILED + ': '))):
                        reason = observation.evidence.reason
                        result_transfer_lost = True
                        break
                    if observation.source_updated:
                        from scripts.aws_target.hana_protocol import SourceIdentity

                        sender.acknowledge(SourceIdentity(prepared.manifest.repository, prepared.manifest.commit,
                                                         prepared.manifest.toolchain))
                        reason = 'The captured Hana source was repaired without another command'
                        break
                    basis = execution.missing_basis(observation, prepared)
                    if isinstance(basis, execution.NoMissingBasis):
                        pass
                    elif source_update_sent:
                        cancellation.interruptible(partial(time.sleep, control_poll))
                        continue
                    else:
                        reason = 'The captured Hana source needs a complete bundle'
                        source_update_sent = True
                        try:
                            with ExitStack() as repair:
                                complete, upload = cancellation.interruptible(partial(
                                    sender.retry_complete, request.source_root, prepared.manifest, basis, staging=repair))
                                if not cancellation.interruptible(partial(
                                        execution.publish_source_update, lifecycle.directory, prepared, complete, objects,
                                        upload_source=upload)):
                                    raise hana_protocol.SourceRefused('The Hana source update was not published')
                        except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError,
                                copies.CopyError) as error:
                            label = ('The Hana source update publication is unresolved'
                                     if isinstance(error, subprocess.SubprocessError)
                                     or isinstance(error.__cause__, subprocess.SubprocessError)
                                     else 'The Hana full-payload repair failed')
                            cause = ' '.join(str(error).splitlines())
                            admission_refusal = execution_identity.HanaCommandAdmissionRefused(f'{label}: {cause}')
                            break
                        cancellation.interruptible(partial(time.sleep, control_poll))
                        continue
                    if time.monotonic() + result_timeout + settlement_seconds >= deadline:
                        reason = short_window_reason
                        result_transfer_lost = True
                        break
                    try:
                        content = cancellation.interruptible(partial(objects.execution_result, prepared.key))
                        cancellation.check()
                        decision = execution.accept_result(lifecycle.directory, prepared, content,
                            transport.host, lambda: hana_source_key(request.source_root))
                        accepted = decision
                        reason = decision.reason if isinstance(decision, hana_result.RejectedHanaResult) else 'The Hana command completed'
                    except hana_result.HanaResultDownloadTimedOut as error:
                        reason = str(error)
                        result_transfer_lost = True
                    except (OSError, ValueError, RuntimeError, ConnectionError):
                        reason = 'The Hana terminal result transfer failed'
                    break
                cancellation.interruptible(partial(time.sleep, control_poll))
    except OffloadInterrupted:
        cancelled = True
        reason = 'The user cancelled the Hana command'
        controller.stop()
        raise
    finally:
        if not unpublished_refusal:
            if cancelled and not execution.execution_path(lifecycle.directory, prepared.key.claim_id).exists():
                settlement = execution.settle_unpublished_claim(lifecycle.directory, claim.reserved.claim.reference,
                    release_claim=release, reason=reason, cancelled=True)
            else:
                fence_window = execution.FenceAcknowledgementWindow(
                    min(deadline, time.monotonic() + settlement_seconds), control_poll)
                settlement = execution.settle_execution(lifecycle.directory, prepared, objects, release_claim=release,
                    reason=reason, fence_window=fence_window, cancelled=cancelled, result_transfer_lost=result_transfer_lost,
                    admission_refusal=admission_refusal)
            evidence.evidence_at = time.time()
            if isinstance(settlement, execution.HanaSettled):
                controller.hana_settlement = settlement
                controller.pending = SettledDispatchOperations()
                evidence.execution = settlement.evidence
                observed = (execution.read_dispatch_observation(lifecycle.directory, prepared)
                            if isinstance(objects.receiver_observation, NoHanaReceiverObservation)
                            else objects.receiver_observation)
                if (not isinstance(observed, execution.HanaObservationUnavailable) and observed.lease_free
                        and observed.key == prepared.key and observed.slot == prepared.slot
                        and (observed.terminated or observed.fenced and not observed.accepted)):
                    evidence.cleanup = "confirmed"
                    evidence.unresolved_count = 0
            elif isinstance(settlement, execution.HanaCleanupPending) and isinstance(settlement.command.outcome,
                    (placement.AttemptCompleted, execution_identity.HanaCommandAdmissionRefused)):
                controller.pending = PendingHanaOperation(settlement.command.outcome, settlement.reason)
                evidence.execution = settlement.command.evidence
            elif isinstance(remember_pending_refusal(claim.reserved.claim.reference, settlement.reason),
                            hana_protocol.NoCommandAdmissionRefusal):
                controller.pending = (PendingHanaOperation(placement.AttemptOutcomeUnavailable(reason), settlement.reason)
                                      if result_transfer_lost else PendingHanaOperation(reason=settlement.reason))
    terminal = settlement.command if isinstance(settlement, execution.HanaCleanupPending) else settlement
    completed = isinstance(terminal, execution.HanaSettled) and isinstance(terminal.outcome, placement.AttemptCompleted)
    context = record.HanaStepContext(request.target, request.verb, repository.key, str(request.repo_root), '',
                                     dict(request.environment))
    charge = OffloadRecordWrite('the Hana attempt charge', partial(
        execution.record_attempt_charge, lifecycle.directory, prepared, evidence.traffic.transfers,
        remote_started_at, time.time()))
    if completed and isinstance(accepted, hana_result.AcceptedHanaResult):
        controller.hana_record_writes.extend((
            OffloadRecordWrite('the Hana result', partial(record.publish_hana_result, accepted, prepared.link, context)),
            charge,
        ))
        evidence.completion = 'confirmed'
        result = accepted.result
        controller.hana_output = HanaCommandOutput(result.stdout, result.stderr)
        return PassedOnTarget(result.execution_seconds) if result.status == 0 else FailedOnTarget(result.status, result.execution_seconds)
    if isinstance(settlement, execution.HanaSettled):
        controller.hana_record_writes.append(charge)
    if isinstance(settlement, execution.HanaSettlementPending):
        if isinstance(terminal, execution.HanaGuestEndedWithoutResult):
            return HanaGuestEndedRun(elapsed_seconds(started), terminal.outcome.reason)
        if (isinstance(controller.pending, PendingHanaOperation)
                and isinstance(refusal := controller.pending.outcome, execution_identity.HanaCommandAdmissionRefused)):
            return HanaCommandAdmissionRefused(refusal.reason, elapsed_seconds(started))
        if isinstance(state, execution_identity.HanaCommandAdmissionRefused):
            return HanaCommandAdmissionRefused(state.reason, elapsed_seconds(started))
        detail = f'{reason}. {settlement.reason}' if result_transfer_lost else settlement.reason
        return LostMacRun(elapsed_seconds(started), detail)
    if isinstance(settlement, (execution.HanaAdmissionRefusalSettled, execution.HanaGuestEndedWithoutResult)):
        reason = settlement.outcome.reason
    if evidence.launch_authorized:
        placement_file = os.environ.get('BUILDLOG_PLACEMENT_FILE', '')
        if placement_file:
            controller.hana_record_writes.append(OffloadRecordWrite('the Hana fallback link', partial(
                record.save_hana_fallback_link, Path(placement_file), prepared.key, prepared.link)))
        controller.hana_record_writes.append(OffloadRecordWrite('the Hana loss', partial(
            record.publish_hana_loss, prepared.key, prepared.link, context, transport.host,
            remote_started_at, time.time(), reason)))
    if isinstance(settlement.outcome, execution_identity.HanaCommandAdmissionRefused):
        return HanaCommandAdmissionRefused(reason, elapsed_seconds(started))
    if isinstance(settlement, execution.HanaGuestEndedWithoutResult):
        return HanaGuestEndedRun(elapsed_seconds(started), reason)
    return LostMacRun(elapsed_seconds(started), reason)


def run_offload(
    controller: ProcessController,
    config: OffloadConfig | hana_placement.HanaControlTransport,
    request: OffloadRequest,
    started: float,
    *,
    cleanup_takeover: bool = True,
) -> MacOffloadResult:
    from scripts.aws_target.hana_placement import HanaControlTransport

    if isinstance(config, HanaControlTransport):
        return run_hana_offload(controller, config, request, started)
    from scripts.copies import copies

    if not target_config.uses_legacy_mac_layout(eligibility.configured_ssh_target(request.target or "mac").platform):
        return declined(eligibility.LINUX_SSH_OFFLOAD_REFUSED, started)
    mac_repository: claim_state.MacRepositoryIdentity | claim_state.NoSavedMacRepository = claim_state.NO_SAVED_MAC_REPOSITORY
    policy_repository: claim_state.MacRepositoryIdentity | claim_state.ResolveMacRepository = claim_state.RESOLVE_MAC_REPOSITORY
    retire_wait = False
    history_key = buildlog_repository.repository_key(str(request.repo_root))
    controller.attempt_evidence.repository_key = history_key
    if isinstance(request.admission, MacClaimFromWait):
        admission = request.admission
        try:
            paths = claim_state.state_paths(request.target)
            claims = claim_state.read_claims(paths)
        except claim_state.StateReadError:
            return declined("state", started)
        held = next((claim for claim in claims
            if claim_state.claim_identity(claim.record) == admission.identity
            and ("replaced_reservation" not in claim.record
                 or claim_state.claim_uses_legacy_fence(claim.record))), None)
        if held is None:
            retire_wait = True
        else:
            saved = claim_state.saved_mac_repository(held.record)
            if isinstance(saved, claim_state.MacRepositoryIdentity) and "remote_host" not in held.record:
                policy_repository = saved
            elif "remote_host" not in held.record:
                retire_wait = True
            else:
                cleanup = adopt_wait_for_cleanup(controller, config, request, saved, held.record["remote_host"], started)
                if not isinstance(cleanup, ClaimReleaseConfirmed):
                    return cleanup
                if isinstance(request.placement, AssignedOffloadRequest):
                    return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
                cleanup_takeover = False
                request = replace(request, admission=UnclaimedMacRun())
    if retire_wait or isinstance(request.admission, UnclaimedMacRun):
        resolved = claim_state.mac_repository_identity(str(request.repo_root))
        if isinstance(resolved, claim_state.WholeMacScope):
            return declined("repo" if config.enabled else "off", started)
        executable = resolved.claim_repository(history_key=claim_state.mac_history_key(history_key))
        if not isinstance(executable, claim_state.MacRepositoryIdentity):
            return declined(claim_state.MAC_HISTORY_KEY_UNAVAILABLE if config.enabled else "off", started)
        mac_repository = policy_repository = executable
    switch_check = target_config.MacSwitchCheck.BEFORE_CLAIM
    # An assigned start requires permission from admission after the claim.
    if (isinstance(request.placement, AssignedOffloadRequest)
            and request.placement.assignment.destination.provider == "mac"
            and request.placement.assignment.destination.target == (request.target or "mac")):
        switch_check = target_config.MacSwitchCheck.AT_LAUNCH_PERMISSION
    decision = eligibility.mac_step_eligibility(config, request.repo_root, request.package, request.verb,
        request.target, kind=request.kind, mac_repository=policy_repository, switch_check=switch_check)
    if isinstance(decision, IneligibleMacStep):
        return declined(decision.reason, started)
    repository = decision
    try:
        with ExitStack() as admission_leases:
            copies.precheck_copy_owner(request.owner)
            root_token = offload_mirror_root.set(mac_mirror_root())
            _ = admission_leases.callback(offload_mirror_root.reset, root_token)
            try:
                mirror = request_mirror(config, replace(request, slot=1), repository)
                admission_leases.enter_context(copies.remote_lease(mirror))
            except copies.BusyRemoteHost:
                return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
            except copies.BusyRemoteMirror:
                write_mirror_busy(config, repository.name, request.target)
                return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
            result = leased_offload(controller, config, request, repository, started, admission_leases,
                                    mac_repository=mac_repository, retire_wait=retire_wait,
                                    cleanup_takeover=cleanup_takeover)
        if isinstance(result, ClaimReleaseConfirmed):
            if isinstance(request.placement, AssignedOffloadRequest):
                return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
            return run_offload(controller, config, replace(request, admission=UnclaimedMacRun()), started,
                               cleanup_takeover=False)
        return result
    except copies.BusyRemoteMirror:
        return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
    except copies.CopyError as error:
        return DeclinedMacRun("copy", elapsed_seconds(started), str(error))


def request_repository_scope(request: OffloadRequest, repository: KnownRepository) -> copies.SelectedRepository:
    from scripts.copies import copies

    scope = request.repository_scope
    return copies.SelectedRepository(repository.name) if isinstance(scope, copies.AllRepositories) else scope


def request_mirror(config: OffloadConfig, request: OffloadRequest, repository: KnownRepository) -> copies.RemoteMirror:
    """Name the coordinator lease that excludes historical Mac cleanup."""
    from scripts.copies import copies

    target = request.target or "mac"
    path = (f"{mac_mirror_root().relative}/{repository.name}"
            if eligibility.configured_ssh_target(target).platform == "macos"
            else remote_mirror(repository, target, request.slot))
    return copies.RemoteMirror(request.owner, request_repository_scope(request, repository),
                               config.host, path, request.holder_session)


def request_remote_folder(config: OffloadConfig, request: OffloadRequest,
                          repository: KnownRepository) -> copies.RemoteFolderRegistration:
    from scripts.copies import copies

    scope = request_repository_scope(request, repository)
    path = remote_mirror(repository, request.target, request.slot)
    if isinstance(offload_fixed_folder.get(), HeldOffloadFolder):
        return copies.RemoteFixedFolder(request.owner, scope, config.host, path, request.holder_session)
    return copies.RemoteMirror(request.owner, scope, config.host, path, request.holder_session)


def cleanup_taken_over_claim(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                             claim: TakenOverMacClaim | TakeoverHostUnreadable,
                             repository: eligibility.RepositoryIdentity, started: float
                             ) -> ClaimReleaseConfirmed | BusyMacDecline | DeclinedMacRun:
    controller.attempt_evidence.slot = claim.slot if isinstance(claim, TakenOverMacClaim) else 0
    checked = check_taken_over_claim(controller, config, claim, repository, request.target)
    observe_cleanup(controller.attempt_evidence, checked)
    report_leftover_check(checked, request)
    if isinstance(checked, LeftoverCheckFailed):
        write_backoff(time.time() + config.unreachable_backoff_s, request.target)
        give_back_claim(controller, request.target)
        return declined("unreachable", started)
    if isinstance(checked, LeftoversRemain) or isinstance(controller.pending, PendingStartOperation):
        controller.attempt_evidence.cleanup = "unconfirmed"
        give_back_claim(controller, request.target)
        return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
    released = release_claim(controller, request.target)
    if isinstance(released, ClaimReleaseUnconfirmed):
        give_back_claim(controller, request.target)
        return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
    return released


def adopt_wait_for_cleanup(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                           saved: claim_state.SavedMacRepository,
                           host: str, started: float,
                           ) -> ClaimReleaseConfirmed | BusyMacDecline | DeclinedMacRun:
    from scripts.copies import copies

    repository = eligibility.UNKNOWN_REPOSITORY
    try:
        with mac_cleanup_lease(saved, host, request.target):
            claim = claim_for_run(controller, config, request, repository)
            if isinstance(claim, MacClaimNotConfirmed):
                return claim_refusal(controller, request, claim, started, claim_from_wait=True)
            if isinstance(claim, (TakenOverMacClaim, TakeoverHostUnreadable)):
                try:
                    if isinstance(claim, TakenOverMacClaim) and (claim.host != host or controller.mac_repository != saved):
                        give_back_claim(controller, request.target)
                        return declined("state", started)
                    return cleanup_taken_over_claim(controller, config, request, claim, repository, started)
                except BaseException:
                    give_back_claim(controller, request.target)
                    raise
            return declined("state", started)
    except copies.BusyRemoteMirror:
        return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
    except copies.CopyError as error:
        return DeclinedMacRun("copy", elapsed_seconds(started), str(error))


def claim_refusal(controller: ProcessController, request: OffloadRequest, claim: MacClaimNotConfirmed,
                  started: float, *, claim_from_wait: bool) -> BusyMacDecline | DeclinedMacRun:
    if claim.reason == claim_state.MAC_HISTORY_KEY_UNAVAILABLE:
        return declined(claim.reason, started)
    if claim.reason in ("busy", "blocked"):
        controller.attempt_evidence.provider = placement.NoProviderClaim()
    if not decline_already_shown(claim.reason, request.last_decline):
        if claim.stdout:
            print(claim.stdout, end="" if claim.stdout.endswith("\n") else "\n", file=sys.stderr, flush=True)
        if claim.stderr:
            print(claim.stderr, end="" if claim.stderr.endswith("\n") else "\n", file=sys.stderr, flush=True)
        if (isinstance(claim, MacClaimChildRefusal) and not isinstance(claim.check, NoWaitClaimCheck)
                and (claim.reason == "busy" or not claim_from_wait)):
            print(claim.check.diagnostic, file=sys.stderr, flush=True)
    if claim.reason == "busy":
        return BusyMacDecline(claim_holder(claim.stdout), elapsed_seconds(started))
    if claim_from_wait and isinstance(claim, MacClaimChildRefusal):
        diagnostic = f"state: claim child exited {claim.status}"
        if not isinstance(claim.check, NoWaitClaimCheck):
            diagnostic += f": {claim.check.diagnostic}"
        return WaitClaimAdoptionDeclined(elapsed_seconds(started), diagnostic=diagnostic)
    return declined(claim.reason, started)


def leased_offload(controller: ProcessController, config: OffloadConfig, request: OffloadRequest,
                   repository: KnownRepository, started: float,
                   lease: ExitStack, *,
                   mac_repository: claim_state.MacRepositoryIdentity | claim_state.NoSavedMacRepository
                   = claim_state.NO_SAVED_MAC_REPOSITORY,
                   retire_wait: bool = False,
                   cleanup_takeover: bool = True) -> MacOffloadResult | ClaimReleaseConfirmed:
    from scripts.copies import copies

    claim = claim_for_run(controller, config, request, repository,
                          mac_repository=mac_repository, retire_wait=retire_wait)
    claim_from_wait = isinstance(request.admission, MacClaimFromWait)
    # Adopt a transferred reservation only once.
    request = replace(request, admission=UnclaimedMacRun())
    if isinstance(claim, (TakenOverMacClaim, TakeoverHostUnreadable)):
        if not cleanup_takeover:
            give_back_claim(controller, request.target)
            return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
        try:
            lease.close()
            if isinstance(claim, TakenOverMacClaim):
                with mac_cleanup_lease(controller.mac_repository, claim.host, request.target):
                    return cleanup_taken_over_claim(controller, config, request, claim, repository, started)
            return cleanup_taken_over_claim(controller, config, request, claim, repository, started)
        except BaseException:
            give_back_claim(controller, request.target)
            raise
    if isinstance(claim, MacClaimNotConfirmed):
        return claim_refusal(controller, request, claim, started, claim_from_wait=claim_from_wait)
    if isinstance(claim, LegacyWaitClaimReleased):
        controller.attempt_evidence.provider = placement.NoProviderClaim()
        return DeclinedMacRun("source_changed", elapsed_seconds(started),
                              "the current repository differs from the retired reservation's assignment")
    saved = controller.mac_repository
    if not isinstance(saved, claim_state.MacRepositoryIdentity):
        _ = release_claim(controller, request.target)
        return declined("state", started)
    if repository.name != saved.mirror_name:
        _ = release_claim(controller, request.target)
        return DeclinedMacRun("state", elapsed_seconds(started), "The claim has a different mirror than the lease")
    repository = KnownRepository(saved.mirror_name, saved.key)
    selected = replace(request, slot=claim.slot)
    released: ClaimReleaseConfirmed | ClaimReleaseUnconfirmed = ClaimReleaseConfirmed()
    process_refusal = False
    try:
        with ExitStack() as remote_folder:
            try:
                controller.fixed_clearance = FixedOffloadClearance.PENDING
                _ = remote_folder.enter_context(remote_fixed_folder(controller, config, selected, repository))
            except (OSError, ValueError, subprocess.SubprocessError, copies.CopyError) as error:
                if isinstance(error, MacFolderReceiptUnavailable):
                    controller.attempt_evidence.execution = execution_identity.ExecutionNotStarted()
                if isinstance(controller.pending, SettledDispatchOperations):
                    _ = release_claim(controller, request.target)
                if not isinstance(controller.pending, SettledDispatchOperations):
                    return LostMacRun(elapsed_seconds(started), str(error))
                if isinstance(error, (BlockingIOError, copies.BusyRemoteMirror)):
                    return BusyMacDecline(LostRunLeftovers(), elapsed_seconds(started))
                if isinstance(error, MacFolderReceiptUnavailable):
                    return DeclinedMacRun("unreachable", elapsed_seconds(started), str(error))
                return MacFolderStateRefusal(elapsed_seconds(started), str(error))
            result = claimed_run(controller, config, selected, repository, started)
            process_refusal = isinstance(result, BusyMacDecline) and _mirror_process_holder(result.holder)
    finally:
        release_ready = (controller.fixed_clearance is FixedOffloadClearance.CONFIRMED
                         or not process_refusal
                         and controller.fixed_clearance is FixedOffloadClearance.RETAINED_AFTER_LAUNCH_REFUSAL)
        if release_ready:
            released = finish_offload_claim(controller, request.target,
                deadline=CommandTimeLimit(config.leftover_timeout_s))
    if process_refusal:
        # A process refusal proves the command did not start.
        # Keep any unconfirmed claim for the watcher.
        if not release_ready or isinstance(released, ClaimReleaseUnconfirmed):
            controller.pending = PendingStartOperation()
            controller.attempt_evidence.cleanup = "unconfirmed"
            controller.attempt_evidence.unresolved_count = UnresolvedLeftoverCount()
        return result
    if (not release_ready
            and isinstance(result, (PassedOnMac, FailedOnMac, NoTestMatchedOnMac, MacSetupFailurePendingCleanup))
            and not controller.mac_verdict_probe_refused
            and isinstance(controller.mac_restart, MacRestartNotConfirmed)
            and isinstance(controller.mac_attempt_boot, claim_state.MacAttemptBoot)):
        # The Mac can restart after the command's cleanup receipt and before folder clearance.
        answer = reconnect_after_mac_verdict(controller, config, request.target)
        if isinstance(answer, MacAttemptRestarted):
            remember_mac_restart(controller, answer)
    if isinstance(controller.mac_restart, MacAttemptRestarted):
        while True:
            checked = settle_restarted_mac(controller, config, selected, repository)
            observe_cleanup(controller.attempt_evidence, checked)
            if isinstance(checked, LeftoversEnded):
                break
            report_leftover_check(checked, selected)
            time.sleep(eligibility.SERVER_ALIVE_INTERVAL_SECONDS)
        while True:
            released = finish_offload_claim(controller, request.target,
                deadline=CommandTimeLimit(config.leftover_timeout_s))
            if isinstance(released, ClaimReleaseConfirmed):
                release_ready = True
                break
            time.sleep(eligibility.SERVER_ALIVE_INTERVAL_SECONDS)
    if controller.mac_verdict_probe_refused:
        if not isinstance(result, MacSetupFailurePendingCleanup):
            return result
    elif not release_ready:
        # These results already keep the claim with their own cause, such as a saved outage fence.
        if isinstance(result, (MacCleanupUnconfirmed, MacRunOutage, MacRecoveryPending)):
            return result
        if isinstance(result, (PassedOnMac, FailedOnMac)):
            print("mac_test: the fixed build folder clearance is unconfirmed", file=sys.stderr, flush=True)
            return result
        return MacCleanupUnconfirmed(elapsed_seconds(started), "the fixed build folder clearance is unconfirmed")
    if isinstance(released, ClaimReleaseUnconfirmed):
        return MacCleanupUnconfirmed(elapsed_seconds(started), released.reason)
    if isinstance(result, MacSetupFailurePendingCleanup):
        print("mac_test: nextest setup failed", file=sys.stderr, flush=True)
        return declined("state", started)
    return result


@contextmanager
def interrupt_handlers(controller: ProcessController) -> Generator[None, None, None]:
    previous_interrupt = signal.getsignal(signal.SIGINT)
    previous_terminate = signal.getsignal(signal.SIGTERM)
    previous_hangup = signal.getsignal(signal.SIGHUP)

    def stop_for_signal(signal_number: int, frame: FrameType | None) -> None:
        _ = frame
        _ = signal.signal(signal.SIGINT, signal.SIG_IGN)
        _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _ = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        if controller.defer_claim_interrupt(signal_number):
            return
        controller.stop()
        cancellation.stop(OffloadInterrupted(signal_number))

    _ = signal.signal(signal.SIGINT, stop_for_signal)
    _ = signal.signal(signal.SIGTERM, stop_for_signal)
    _ = signal.signal(signal.SIGHUP, stop_for_signal)
    try:
        yield
    finally:
        _ = signal.signal(signal.SIGINT, previous_interrupt)
        _ = signal.signal(signal.SIGTERM, previous_terminate)
        _ = signal.signal(signal.SIGHUP, previous_hangup)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    _ = run.add_argument("--repo-root", required=True)
    _ = run.add_argument("--source-root", default="")
    _ = run.add_argument("--package", default="")
    _ = run.add_argument("--verb", choices=("nextest", "check", "clippy", "mend-check", "mend-fix", "doc", "build"), default="nextest")
    _ = run.add_argument("--kind", default="")
    _ = run.add_argument("--call-id", required=True)
    _ = run.add_argument("--run-id", default="")
    _ = run.add_argument("--settings", default="")
    _ = run.add_argument("--target", default="")
    _ = run.add_argument("--assignment-file", default="")
    _ = run.add_argument("--last-decline", choices=("busy", "blocked"), default="")
    _ = run.add_argument("--filter-run", action="store_true")
    _ = run.add_argument("--copy", action="store_true")
    _ = run.add_argument("--claim-owner-pid", type=int, default=0)
    for field in ("claim-id", "episode", "attempt", "claim-session"):
        _ = run.add_argument("--" + field, default="")
    _ = run.add_argument("--result")
    _ = run.add_argument("--env", dest="environment", action="append", default=[])
    _ = run.add_argument("--fetch")
    _ = run.add_argument("nextest_words", nargs=argparse.REMAINDER)
    return root


def holder_session() -> str:
    """Use the unit owner session before the shell session."""
    from scripts.build_hold import owning_session

    owner = owning_session.owning_session()
    if isinstance(owner, OwningSession):
        return owner.session_id
    return os.environ.get("CODEX_THREAD_ID") or f"pid-{os.getpid()}"


def request_from_arguments(arguments: CliArguments) -> OffloadRequest:
    from scripts.copies import copies

    words = arguments.nextest_words
    if words[:1] == ["--"]:
        words = words[1:]
    last_decline: LastMacDecline = NO_PRIOR_MAC_DECLINE
    if arguments.last_decline == "busy":
        last_decline = PriorMacDecline("busy")
    elif arguments.last_decline == "blocked":
        last_decline = PriorMacDecline("blocked")
    assigned: DirectOffloadRequest | AssignedOffloadRequest = DirectOffloadRequest()
    if arguments.assignment_file:
        from scripts.build_queue import admission_client, admission_protocol as wire

        saved = admission_client.read_assignment(Path(arguments.assignment_file))
        if not isinstance(saved, wire.Assignment):
            raise ValueError("offload requires a remote assignment")
        assigned = AssignedOffloadRequest(saved.assignment)
        if saved.assignment.destination.target != "mac" or arguments.target:
            arguments.target = saved.assignment.destination.target
    return OffloadRequest(
        placement=assigned,
        repo_root=claim_worktree_path(arguments.repo_root),
        source=StagedDocSnapshot(Path(arguments.source_root).resolve()) if arguments.source_root else RepositoryWorkingTree(),
        owner=copies.source_owner(Path(arguments.repo_root)),
        holder_session=holder_session(),
        package=arguments.package,
        call_id=arguments.call_id,
        run_id=arguments.run_id,
        result=result_destination(arguments.result),
        nextest_words=tuple(words),
        last_decline=last_decline,
        copy=arguments.copy,
        verb=arguments.verb,
        kind=arguments.kind,
        target=arguments.target,
        environment=tuple((name, os.environ[name]) for name in arguments.environment),
        fetch=FetchFolder(arguments.fetch.removesuffix("/")) if arguments.fetch is not None else NO_FETCH,
        admission=MacClaimFromWait(
            arguments.claim_owner_pid,
            claim_state.ClaimIdentity(arguments.claim_id, arguments.episode, arguments.attempt),
            OwningSession(arguments.claim_session) if arguments.claim_session else NoOwningSession(),
        ) if arguments.claim_owner_pid else UnclaimedMacRun(),
    )


def restore_ignored_interrupt_default(arguments: CliArguments) -> None:
    if (
        arguments.command == "run"
        and signal.getsignal(signal.SIGINT) == signal.SIG_IGN
    ):
        _ = signal.signal(signal.SIGINT, signal.SIG_DFL)


def persist_attempt(request: OffloadRequest, result: MacOffloadResult,
                    evidence: AttemptEvidence, started: float) -> None:
    """Append each attempt independently of the final verify call target."""
    from scripts.buildlog import record

    class MeasuredSshAttempt(record.SshAttempt):
        transfers: list[transfer_bytes.TransferBytes]
        sent_bytes: int
        received_bytes: int

    if not request.target:
        return
    repository_key = evidence.repository_key
    if isinstance(repository_key, ReadAttemptRepository):
        repository = eligibility.repository_identity(request.repo_root)
        repository_key = (repository.key or store.UNKNOWN_IDENTITY
                          if isinstance(repository, KnownRepository) else store.UNKNOWN_IDENTITY)
    queued = os.environ.get("BUILDLOG_MEM_WAIT_SINCE", "")
    first = os.environ.get("BUILDLOG_MEM_WAIT_FIRST_FILE", "")
    if first and Path(first).is_file():
        queued = Path(first).read_text().strip()
    outcome = ("passed" if isinstance(result, (PassedOnMac, PassedOnTarget)) else "failed"
               if isinstance(result, (FailedOnMac, FailedOnTarget)) else "lost"
               if isinstance(result, LostMacRun) else "no_tests"
               if isinstance(result, NoTestMatchedOnMac) else "declined")
    attempt: MeasuredSshAttempt = {
        "call_id": request.call_id, "target": request.target,
        "repo_identity": repository_key,
        "queued_at": float(queued) if queued else time.time() - elapsed_seconds(started),
        "departed_at": time.time() - elapsed_seconds(started), "slot": evidence.slot,
        "outcome": outcome, "completion": evidence.completion, "cleanup": evidence.cleanup,
        "unresolved_count": evidence.unresolved_count if isinstance(evidence.unresolved_count, int) else None,
        "evidence_at": evidence.evidence_at or time.time(),
        "transfers": evidence.traffic.transfers,
        "sent_bytes": sum(transfer["sent_bytes"] for transfer in evidence.traffic.transfers),
        "received_bytes": sum(transfer["received_bytes"] for transfer in evidence.traffic.transfers),
    }
    if isinstance(result, LostMacRun):
        attempt["reason"] = result.detail
    if isinstance(result, HanaCommandAdmissionRefused):
        attempt["reason"] = result.reason
    if isinstance(result, (DeclinedMacRun, BusyMacDecline)):
        attempt["reason"] = (result.detail if isinstance(result, DeclinedMacRun) and result.detail
                             and not isinstance(result, MacFolderStateRefusal) else result.reason)
    record.ssh_attempt(attempt)


class DirectPlacementConstraintBuilder(Protocol):
    """The fixed source policy used by a direct pinned offload request."""

    def __call__(self, repo_root: Path, package: str,
                 kind: Literal["check", "lint", "doc", "test", "build", "example", "final"],
                 command: tuple[str, ...], session: claim_state.SubmittingSession, source_key: execution_identity.SourceIdentity,
                 *, selection: Pinned, provider_settings: placement.ProviderSettings) -> placement.PlacementConstraints: ...


def submit_direct_placement(request: OffloadRequest, since: float,
                            config: OffloadConfig | hana_placement.HanaControlTransport, *,
                            episode: str = "") -> OffloadRequest:
    """A direct caller keeps its fixed destination through queue placement."""
    from scripts.build_queue import admission_client, admission_protocol as wire, admission_records as records
    from scripts.aws_target.hana_placement import HanaControlTransport
    start = process_identity.process_start(os.getpid())
    if not isinstance(start, process_identity.Started):
        raise wire.AdmissionUnavailable("the submitting process is unavailable")
    measured_key = treekey.tree_key(str(request.source_root))
    source_key = (execution_identity.SourceKeyKnown(measured_key) if measured_key is not None
                  else execution_identity.SourceKeyUnavailable("the source tree key is unavailable"))
    session = claim_state.submitting_session(claim_state.CALLING_SESSION)
    command = ("cargo", request.verb, *(("run",) if request.verb == "nextest" else ()), *request.nextest_words)
    episode = episode or uuid.uuid4().hex
    plan = admission_client.caller_step_plan()
    with admission_client.declared_step(plan if isinstance(plan, records.StepPlan) else records.StepPlan(1, 1)):
        local = admission_client.step_request(list(command), str(request.repo_root),
            wire.Owner(os.getpid(), start.start), since, "", episode)
    builder = cast(DirectPlacementConstraintBuilder, getattr(
        import_module("scripts.build_targets.build_targets"), "fixed_placement_constraints"))
    constraints = builder(request.repo_root, request.package,
        cast(Literal["check", "lint", "doc", "test", "build", "example", "final"], request.kind or eligibility.verb_kind(request.verb)),
        command, session, source_key, selection=Pinned(request.target or "mac"),
        provider_settings=placement.ExplicitProviderSettings(config.settings.resolve()) if isinstance(config, HanaControlTransport)
            else placement.ExplicitProviderSettings(config.source.resolve()) if isinstance(config.source, Path)
            else placement.ConfiguredProviderSettings())
    submitted = wire.PlacementRequest(episode, placement.SubmittingOwner(store.host_name(), os.getpid(), start.start),
        since, local.profile, constraints, identity=local.identity, run=local.run,
        prerequisite=placement.TokenNotRequired(), plan=local.plan)
    while True:
        reply = admission_client.request_placement(submitted)
        if isinstance(reply, wire.Assignment):
            return replace(request, target=(request.target if reply.assignment.destination.target == "mac"
                                            else reply.assignment.destination.target),
                           slot=reply.assignment.destination.slot or 1,
                           placement=AssignedOffloadRequest(reply.assignment))
        if not isinstance(reply, wire.PlacementWait):
            raise wire.AdmissionUnavailable("the fixed remote assignment did not permit execution")
        time.sleep(records.read_memory_config().waiting_pass_seconds)


def report_placement_result(controller: ProcessController, request: OffloadRequest, result: MacOffloadResult, *,
                            direct: bool = False) -> None:
    """Report a settled adapter path without inventing a remote process identity."""
    from scripts.build_queue import admission_client, admission_protocol as wire, admission_records

    if not isinstance(request.placement, AssignedOffloadRequest):
        return
    assigned = request.placement.assignment
    if isinstance(result, DeclinedMacRun) and result.reason == claim_state.MAC_HISTORY_KEY_UNAVAILABLE:
        _ = admission_client.cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, assigned.episode, assigned.owner, result.reason))
        return
    evidence = controller.attempt_evidence
    provider = evidence.provider
    process_refusal = isinstance(result, BusyMacDecline) and _mirror_process_holder(result.holder)
    path = (placement.DispatchPathSettled() if process_refusal or isinstance(controller.pending, SettledDispatchOperations)
            else placement.DispatchPathPending("a claim or start child remains active"))
    if direct and assigned.destination.provider == "mac" and isinstance(result, BusyMacDecline):
        _ = admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assigned, provider,
            evidence.execution, placement.AttemptCancelled(result.reason), path))
        return
    if (isinstance(provider, placement.ProviderClaimReference)
            and (provider.episode, provider.attempt) != (assigned.episode, assigned.attempt)):
        if isinstance(controller.pending, SettledDispatchOperations):
            reason = result.reason if isinstance(result, (DeclinedMacRun, BusyMacDecline)) else "cleanup completed"
            _ = admission_client.claim_failure(wire.ClaimFailure(uuid.uuid4().hex, assigned, reason, provider))
        return
    if not isinstance(controller.hana_settlement, NoHanaSettlement):
        settled = controller.hana_settlement
        reference = (placement.assigned_claim_reference(assigned) if isinstance(provider, placement.NoProviderClaim)
                     else provider)
        _ = admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assigned, reference,
            settled.evidence, settled.outcome, placement.DispatchPathSettled()))
        return
    if isinstance(provider, placement.NoProviderClaim):
        reason = result.reason if isinstance(result, (DeclinedMacRun, BusyMacDecline)) else "claim unavailable"
        refusal_settings = result.refusal_settings if isinstance(result, DeclinedMacRun) else admission_records.NoRefusalSettings()
        _ = admission_client.claim_failure(wire.ClaimFailure(uuid.uuid4().hex, assigned, reason,
            refusal_settings=refusal_settings))
        return
    if isinstance(controller.pending, PendingHanaOperation):
        _ = admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assigned, provider,
            evidence.execution, controller.pending.outcome,
            placement.DispatchPathPending(controller.pending.reason)))
        return
    outcome: placement.AttemptOutcome
    if isinstance(result, (PassedOnMac, PassedOnTarget)):
        outcome = placement.AttemptCompleted(0)
    elif isinstance(result, (FailedOnMac, FailedOnTarget)):
        outcome = placement.AttemptCompleted(result.status)
    elif isinstance(result, NoTestMatchedOnMac):
        outcome = placement.AttemptDeclined("no_tests")
    elif isinstance(result, MacRunRestarted):
        outcome = (placement.AttemptLost(placement.MacOutage.MAC_STATUS_MISSING, result.observed_at)
                   if evidence.launch_authorized else placement.PrelaunchRefused("busy"))
    elif isinstance(result, MacRunOutage):
        outcome = placement.AttemptLost(placement.MacOutage.MAC_STATUS_MISSING, result.outage_since)
    elif process_refusal:
        # The launcher refused. The queue can retry when the watcher clears the separate provider claim.
        outcome = (placement.AttemptDeclined("busy") if evidence.launch_authorized
                   else placement.PrelaunchRefused("busy"))
    elif (isinstance(result, (LostMacRun, BusyMacDecline)) and evidence.cleanup == "confirmed"
          and isinstance(controller.pending, SettledDispatchOperations)):
        reason = result.reason if isinstance(result, BusyMacDecline) else "lost"
        outcome = (placement.PrelaunchRefused(reason)
                   if not evidence.launch_authorized and isinstance(evidence.execution, execution_identity.ExecutionNotStarted)
                   else placement.AttemptDeclined(reason))
    elif (isinstance(result, (DeclinedMacRun, BusyMacDecline))
          and isinstance(evidence.execution, execution_identity.ExecutionNotStarted)):
        outcome = placement.PrelaunchRefused(result.reason)
    elif isinstance(result, (DeclinedMacRun, BusyMacDecline)) and evidence.completion == "confirmed":
        outcome = placement.AttemptDeclined(result.reason)
    else:
        outcome = placement.AttemptOutcomeUnavailable("the provider has unresolved execution or cleanup")
    _ = admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assigned, provider,
                                                               evidence.execution, outcome, path))


def write_attempt_records(controller: ProcessController, request: OffloadRequest, result: MacOffloadResult, started: float,
                          hana_writes: Sequence[OffloadRecordWrite] = (), *, direct: bool = False) -> None:
    writes = (
        *hana_writes,
        OffloadRecordWrite('the placement report', partial(report_placement_result, controller, request, result,
                                                          direct=direct)),
        OffloadRecordWrite('the attempt', partial(persist_attempt, request, result, controller.attempt_evidence, started)),
    )
    for entry in writes:
        try:
            _ = entry.write()
        except Exception as error:
            with suppress(Exception):
                if entry in hana_writes:
                    store.note_error(f'Could not record {entry.name}: {error}')
                if sys.stderr is not None:
                    print(f'offload: Cannot record {entry.name} ({type(error).__name__}).', file=sys.stderr)


def publish_offload_result(controller: ProcessController, request: OffloadRequest, result: MacOffloadResult) -> int:
    """Deliver the command output and publish the caller's result."""
    output = controller.hana_output
    if output.stdout:
        _ = sys.stdout.buffer.write(output.stdout)
        _ = sys.stdout.buffer.flush()
    if output.stderr:
        _ = sys.stderr.buffer.write(output.stderr)
        _ = sys.stderr.buffer.flush()
    return write_result(result, request.result, request.last_decline, request.verb, request.target,
                        controller.attempt_evidence, request.fetch)


def report_result_details(request: OffloadRequest, result: MacOffloadResult) -> None:
    """Print the Mac fetch or fix summary after publication."""
    if sys.stdout is None:
        return
    if isinstance(request.fetch, FetchFolder):
        report_fetch(request.fetch, fetch_result(result))
    if request.verb == "mend-fix" and isinstance(result, PassedOnMac):
        report_fix(result.fix)


def report_offload_completion(controller: ProcessController, request: OffloadRequest,
                              result: MacOffloadResult, started: float, *, direct: bool = False,
                              published: bool = True) -> None:
    """Print the summary after publication and record the attempt."""
    with suppress(Exception):
        try:
            if published:
                report_result_details(request, result)
                if sys.stderr is not None and isinstance(controller.pending, PendingHanaOperation):
                    print(f'offload: Hana cleanup pending. {controller.pending.reason}', file=sys.stderr)
        finally:
            write_attempt_records(controller, request, result, started,
                                  controller.hana_record_writes if published else (), direct=direct)


def main() -> int:
    override_guard.refuse_overrides(Path(__file__), "mac_test/offload.py")
    from scripts.build_queue import admission_protocol as wire

    cli = parser()
    arguments = cli.parse_args(namespace=CliArguments())
    if arguments.environment and arguments.verb != "nextest":
        cli.error("--env applies only to nextest runs")
    if arguments.fetch is not None and (arguments.verb != "nextest" or arguments.copy):
        cli.error("--fetch applies only to non-copy nextest runs")
    for name in arguments.environment:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
            cli.error(f"--env {name}: not a variable name")
        if name == floor_claims.MIRROR_LEASE_FDS:
            print(f"offload: --env {name}: the runner sets it; it is not forwarded.", file=sys.stderr)
            return 2
        if name not in os.environ:
            cli.error(f"--env {name}: not set here")
    if arguments.fetch is not None and not plain_fetch_folder(arguments.fetch):
        cli.error("--fetch: not a plain relative folder")
    if arguments.verb != "nextest" and (arguments.copy or arguments.filter_run):
        cli.error("--copy and --filter-run apply only to nextest")
    if arguments.source_root and arguments.verb != "doc":
        cli.error("--source-root applies only to a staged doc snapshot")
    restore_ignored_interrupt_default(arguments)
    request = request_from_arguments(arguments)
    settings = arguments.settings
    if arguments.target:
        target_settings = eligibility.configured_ssh_target(arguments.target).settings.expanduser().resolve()
        if settings and Path(settings).expanduser().resolve() != target_settings:
            cli.error(f"--settings {Path(settings).expanduser().resolve()} differs from "
                      + f"--target {arguments.target} settings {target_settings}")
        settings = str(target_settings)
    from scripts.aws_target import hana_placement as hana

    target = eligibility.configured_ssh_target(request.target or 'mac')
    transport = hana.read_execution_transport(target)
    if not isinstance(transport, hana.HanaControlTransport) and not target_config.uses_legacy_mac_layout(target.platform):
        return write_result(declined(eligibility.LINUX_SSH_OFFLOAD_REFUSED, time.monotonic()),
                            request.result, request.last_decline, request.verb, request.target, fetch=request.fetch)
    config: OffloadConfig | hana.HanaControlTransport = (transport if isinstance(transport, hana.HanaControlTransport)
        else eligibility.read_config(Path(settings), target=target.name) if settings else eligibility.read_config())
    if isinstance(request.placement, AssignedOffloadRequest):
        request = replace(request, slot=request.placement.assignment.destination.slot or 1)
    controller = ProcessController()
    started = time.monotonic()
    result: MacOffloadResult = LostMacRun(0, "runner did not complete")
    direct = isinstance(request.placement, DirectOffloadRequest)
    since = time.time()
    published = False
    try:
        if direct:
            request = submit_direct_placement(request, since, config)
        while True:
            with interrupt_handlers(controller), transfer_bytes.measure_transfers(controller.attempt_evidence.traffic):
                result = run_offload(controller, config, request, started)
            source_changed = (isinstance(result, DeclinedMacRun) and result.reason == "source_changed"
                              and not isinstance(controller.pending, PendingHanaOperation))
            restarted = isinstance(result, MacRunRestarted)
            if not direct or not (source_changed or restarted):
                break

            report_placement_result(controller, request, result)
            persist_attempt(request, result, controller.attempt_evidence, started)
            assert isinstance(request.placement, AssignedOffloadRequest)
            assigned = request.placement.assignment
            if source_changed:
                from scripts.build_queue import admission_client

                _ = admission_client.cancel_placement(wire.CancelPlacement(
                    uuid.uuid4().hex, assigned.episode, assigned.owner, "source changed before dispatch"))
            else:
                print("mac_test: the Mac restarted; waiting for a new attempt", flush=True)
            request = replace(request, placement=DirectOffloadRequest(), admission=UnclaimedMacRun())
            controller = ProcessController()
            started = time.monotonic()
            result = LostMacRun(0, "replacement placement did not complete")
            request = submit_direct_placement(request, since, config, episode=assigned.episode if restarted else "")
        status = publish_offload_result(controller, request, result)
    except OffloadInterrupted as interrupted:
        result = LostMacRun(elapsed_seconds(started), f"interrupted by signal {interrupted.signal_number}")
        status = 128 + interrupted.signal_number
    except Exception:
        if sys.stderr is not None:
            traceback.print_exc()
        if isinstance(request.result, ResultFile):
            try:
                request.result.path.unlink(missing_ok=True)
            except OSError:
                pass
        status = 75
    else:
        published = True
    report_offload_completion(controller, request, result, started, direct=direct, published=published)
    return status


def flush_cli_output() -> None:
    """Prevent failed output from changing the exit status at Python shutdown."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            _ = stream.flush()
        except OSError:
            # Python can retry the failed flush at shutdown.
            with suppress(OSError, ValueError), open(os.devnull, "wb") as sink:
                _ = os.dup2(sink.fileno(), stream.fileno())
        except ValueError:
            pass


if __name__ == "__main__":
    exit_status = main()
    flush_cli_output()
    raise SystemExit(exit_status)
